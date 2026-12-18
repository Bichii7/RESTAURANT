-- =====================================================================
-- Restaurant app: sign-in and data functions for Supabase.
-- Safe to run again. It deletes nothing. It touches only the "restaurant"
-- section and functions whose names start with rest_.
-- =====================================================================
create extension if not exists pgcrypto with schema extensions;

alter table restaurant.staff add column if not exists pin_crypt text;

create table if not exists restaurant.sessions (
  token_hash text primary key,
  staff_id bigint not null references restaurant.staff(id) on delete cascade,
  expires timestamptz not null
);

-- The tables are private: the web page can only use the rest_ functions below.
do $$ declare t text; begin
  for t in select tablename from pg_tables where schemaname = 'restaurant' loop
    execute format('alter table restaurant.%I enable row level security', t);
  end loop;
end $$;
revoke all on schema restaurant from anon, authenticated;
revoke all on all tables in schema restaurant from anon, authenticated;

-- ---------- helpers (not reachable from the web page) ----------
create or replace function restaurant.stamp() returns text
language sql stable set search_path = '' as
$$ select to_char(now() at time zone 'Africa/Nairobi', 'YYYY-MM-DD HH24:MI:SS') $$;

-- Checks a PIN saved by the old Streamlit app (PBKDF2-SHA256, 100000 rounds), so existing PINs keep working.
create or replace function restaurant._legacy_ok(p_pin text, p_salt text, p_hash text) returns boolean
language plpgsql immutable set search_path = extensions, public, pg_catalog as $$
declare u bytea; acc bit(256); pw bytea := convert_to(p_pin, 'UTF8'); i int;
begin
  if p_hash !~ '^[0-9a-f]{64}$' or p_salt !~ '^([0-9a-f]{2})+$' then return false; end if;
  u := hmac(decode(p_salt, 'hex') || '\x00000001'::bytea, pw, 'sha256');
  acc := ('x' || encode(u, 'hex'))::bit(256);
  for i in 2..100000 loop
    u := hmac(u, pw, 'sha256');
    acc := acc # ('x' || encode(u, 'hex'))::bit(256);
  end loop;
  return acc = ('x' || p_hash)::bit(256);
end $$;

create or replace function restaurant._me(p_token text) returns restaurant.staff
language plpgsql set search_path = restaurant, extensions, public, pg_catalog as $$
declare x restaurant.sessions; s restaurant.staff;
begin
  select * into x from sessions where token_hash = encode(digest(coalesce(p_token, ''), 'sha256'), 'hex') and expires > now();
  if not found then raise exception 'Please sign in again.'; end if;
  select * into s from staff where id = x.staff_id and active = 1;
  if not found then raise exception 'Please sign in again.'; end if;
  if x.expires < now() + interval '11 hours' then
    update sessions set expires = now() + interval '12 hours' where token_hash = x.token_hash;
  end if;
  return s;
end $$;

create or replace function restaurant._need(s restaurant.staff, p_roles text[]) returns void
language plpgsql set search_path = pg_catalog as $$
begin
  if not (s.role = any(p_roles)) then raise exception 'You are not allowed to do that.'; end if;
end $$;

create or replace function restaurant._pin_ok(p text) returns void
language plpgsql set search_path = pg_catalog as $$
begin
  if coalesce(p, '') !~ '^\d{6,8}$' then raise exception 'PIN must be 6 to 8 digits.'; end if;
end $$;

-- The only way stock changes: update the balance and write the ledger line together.
create or replace function restaurant._move(p_stock bigint, p_qty double precision, p_reason text, p_who text, p_note text default '') returns void
language plpgsql set search_path = restaurant, public, pg_catalog as $$
declare s restaurant.stock; bal numeric;
begin
  select * into s from stock where id = p_stock for update;
  bal := round((s.qty + p_qty)::numeric, 3);
  if bal < 0 then raise exception 'Only % % of % in stock.', s.qty, s.unit, s.name; end if;
  update stock set qty = bal where id = p_stock;
  insert into stock_moves(stock_id, at, reason, qty, balance, staff_name, note)
  values (p_stock, stamp(), p_reason, round(p_qty::numeric, 3), bal, p_who, trim(coalesce(p_note, '')));
end $$;

create or replace function restaurant._retotal(p_order bigint) returns void
language sql set search_path = restaurant, public, pg_catalog as
$$ update orders set total = (select coalesce(sum(price * qty), 0) from order_items where order_id = p_order) where id = p_order $$;

-- ---------- sign in ----------
create or replace function public.rest_login(p_name text, p_pin text) returns jsonb
language plpgsql security definer set search_path = restaurant, extensions, public, pg_catalog as $$
declare s staff; lk logins; ok boolean := false; tok text; f int;
begin
  select * into s from staff where lower(name) = lower(trim(coalesce(p_name, ''))) and active = 1;
  if not found then return jsonb_build_object('error', 'Wrong name or PIN.'); end if;
  select * into lk from logins where staff_id = s.id;
  if lk.locked_until is not null and lk.locked_until > stamp() then
    return jsonb_build_object('error', 'Too many wrong PINs. Try again in 15 minutes.');
  end if;
  if coalesce(p_pin, '') ~ '^\d{4,8}$' then
    if s.pin_crypt is not null then
      ok := s.pin_crypt = crypt(p_pin, s.pin_crypt);
    else
      ok := _legacy_ok(p_pin, s.salt, s.pin_hash);
      if ok then update staff set pin_crypt = crypt(p_pin, gen_salt('bf', 8)) where id = s.id; end if;
    end if;
  end if;
  if ok then
    delete from logins where staff_id = s.id;
    delete from sessions where expires < now();
    tok := encode(gen_random_bytes(24), 'hex');
    insert into sessions values (encode(digest(tok, 'sha256'), 'hex'), s.id, now() + interval '12 hours');
    return jsonb_build_object('token', tok, 'user', jsonb_build_object('id', s.id, 'name', s.name, 'role', s.role));
  end if;
  f := coalesce(case when lk.locked_until = '' then lk.fails end, 0) + 1;
  insert into logins values (s.id, f,
    case when f >= 5 then to_char((now() at time zone 'Africa/Nairobi') + interval '15 minutes', 'YYYY-MM-DD HH24:MI:SS') else '' end)
  on conflict (staff_id) do update set fails = excluded.fails, locked_until = excluded.locked_until;
  return jsonb_build_object('error', 'Wrong name or PIN.');
end $$;

create or replace function public.rest_logout(p_token text) returns void
language sql security definer set search_path = restaurant, extensions, public, pg_catalog as
$$ delete from sessions where token_hash = encode(digest(coalesce(p_token, ''), 'sha256'), 'hex') $$;

-- ---------- everything a screen needs, in one go ----------
create or replace function public.rest_state(p_token text) returns jsonb
language plpgsql security definer set search_path = restaurant, extensions, public, pg_catalog as $$
declare me staff; res jsonb;
begin
  me := _me(p_token);
  res := jsonb_build_object(
    'user', jsonb_build_object('id', me.id, 'name', me.name, 'role', me.role),
    'now', stamp(),
    'settings', (select coalesce(jsonb_object_agg(key, value), '{}'::jsonb) from restaurant.settings where key in ('business', 'vat')),
    'tables', (select coalesce(jsonb_agg(to_jsonb(t) order by t.id), '[]'::jsonb) from dining_tables t),
    'menu', (select coalesce(jsonb_agg(to_jsonb(m) order by m.category, m.name), '[]'::jsonb) from menu m where me.role = 'Manager' or m.active = 1),
    'orders', (select coalesce(jsonb_agg(jsonb_build_object(
        'id', o.id, 'table_id', o.table_id, 'staff_name', o.staff_name, 'created', o.created, 'total', o.total,
        'last_line', (select max(i.id) from order_items i where i.order_id = o.id),
        'lines', (select coalesce(jsonb_agg(jsonb_build_object('id', i.id, 'name', i.name, 'qty', i.qty, 'price', i.price) order by i.id), '[]'::jsonb)
                  from order_items i where i.order_id = o.id)
      ) order by o.created, o.id), '[]'::jsonb) from orders o where o.status = 'open'),
    'reservations', (select coalesce(jsonb_agg(to_jsonb(r) order by r."at"), '[]'::jsonb) from reservations r where r.status = 'booked'));
  if me.role = 'Manager' then
    res := res || jsonb_build_object(
      'stock', (select coalesce(jsonb_agg(to_jsonb(s) order by s.name), '[]'::jsonb) from stock s),
      'recipes', (select coalesce(jsonb_agg(to_jsonb(r)), '[]'::jsonb) from recipe r),
      'staff', (select coalesce(jsonb_agg(jsonb_build_object('id', f.id, 'name', f.name, 'role', f.role, 'active', f.active) order by f.name), '[]'::jsonb) from staff f));
  end if;
  return res;
end $$;

-- ---------- orders ----------
create or replace function public.rest_place_order(p_token text, p_table_id bigint, p_items jsonb, p_order_id bigint default null) returns bigint
language plpgsql security definer set search_path = restaurant, extensions, public, pg_catalog as $$
declare me staff; oid bigint := p_order_id; k text; q int; m menu; r record; need double precision; line bigint; n int := 0;
begin
  perform pg_advisory_xact_lock(727001);
  me := _me(p_token);
  if oid is null and p_table_id is not null then
    select id into oid from orders where table_id = p_table_id and status = 'open';
  end if;
  if oid is null then
    insert into orders(table_id, staff_id, staff_name, created) values (p_table_id, me.id, me.name, stamp()) returning id into oid;
  elsif not exists (select 1 from orders where id = oid and status = 'open') then
    raise exception 'That order is already closed.';
  end if;
  if exists (select 1 from restaurant.payments where order_id = oid and status = 'pending') then
    raise exception 'An M-Pesa prompt is waiting on this order. Check its status first.';
  end if;
  for k, q in select key, value::int from jsonb_each_text(coalesce(p_items, '{}'::jsonb)) loop
    continue when q <= 0;
    n := n + 1;
    select * into m from menu where id = k::bigint and active = 1;
    if not found then raise exception 'A selected item is no longer on the menu.'; end if;
    insert into order_items(order_id, menu_id, name, price, qty) values (oid, m.id, m.name, m.price, q) returning id into line;
    for r in select rc.stock_id, rc.qty, s.name, s.qty as have from recipe rc join stock s on s.id = rc.stock_id where rc.menu_id = m.id loop
      need := r.qty * q;
      if r.have + 1e-9 < need then raise exception 'Not enough % for % x %.', r.name, q, m.name; end if;
      perform _move(r.stock_id, -least(need, r.have), 'Sale', me.name, 'Order #' || oid);
      insert into item_usage values (line, r.stock_id, need);
    end loop;
  end loop;
  if n = 0 then raise exception 'Add at least one item.'; end if;
  perform _retotal(oid);
  return oid;
end $$;

create or replace function public.rest_pay(p_token text, p_order_id bigint, p_method text, p_reference text, p_expected double precision) returns void
language plpgsql security definer set search_path = restaurant, extensions, public, pg_catalog as $$
declare me staff; o orders; ref text := upper(trim(coalesce(p_reference, '')));
begin
  perform pg_advisory_xact_lock(727001);
  me := _me(p_token);
  perform _need(me, array['Manager', 'Cashier']);
  if p_method not in ('Cash', 'M-Pesa', 'Card') then raise exception 'Choose how the customer paid.'; end if;
  if p_method = 'M-Pesa' and ref = '' then raise exception 'Enter the M-Pesa transaction code.'; end if;
  if p_method <> 'M-Pesa' then ref := ''; end if;
  select * into o from orders where id = p_order_id and status = 'open';
  if not found then raise exception 'That order is already closed.'; end if;
  if exists (select 1 from restaurant.payments where order_id = o.id and status = 'pending') then
    raise exception 'An M-Pesa prompt is waiting on this order. Check its status first.';
  end if;
  if p_expected is not null and abs(o.total - p_expected) > .001 then raise exception 'The bill changed. Check the new total and try again.'; end if;
  if p_method = 'M-Pesa' and exists (select 1 from orders where reference = ref and payment = 'M-Pesa') then
    raise exception 'That M-Pesa code has already been used.';
  end if;
  update orders set status = 'paid', closed = stamp(), payment = p_method, reference = ref where id = o.id;
end $$;

create or replace function public.rest_cancel_order(p_token text, p_order_id bigint) returns void
language plpgsql security definer set search_path = restaurant, extensions, public, pg_catalog as $$
declare me staff; u record;
begin
  perform pg_advisory_xact_lock(727001);
  me := _me(p_token);
  perform _need(me, array['Manager', 'Cashier']);
  if not exists (select 1 from orders where id = p_order_id and status = 'open') then raise exception 'Only open orders can be cancelled.'; end if;
  if exists (select 1 from restaurant.payments where order_id = p_order_id and status = 'pending') then
    raise exception 'An M-Pesa prompt is waiting on this order. Check its status first.';
  end if;
  for u in select iu.stock_id, iu.qty from item_usage iu join order_items i on i.id = iu.order_item_id where i.order_id = p_order_id loop
    perform _move(u.stock_id, u.qty, 'Cancelled order', me.name, 'Order #' || p_order_id);
  end loop;
  update orders set status = 'cancelled', closed = stamp() where id = p_order_id;
end $$;

create or replace function public.rest_receipt(p_token text, p_order_id bigint) returns jsonb
language plpgsql security definer set search_path = restaurant, extensions, public, pg_catalog as $$
declare me staff; o record;
begin
  me := _me(p_token);
  perform _need(me, array['Manager', 'Cashier']);
  select od.*, t.name as tname into o from orders od left join dining_tables t on t.id = od.table_id where od.id = p_order_id;
  if not found then raise exception 'Order not found.'; end if;
  return jsonb_build_object('id', o.id, 'table', o.tname, 'staff', o.staff_name, 'when', coalesce(o.closed, o.created),
    'total', o.total, 'payment', o.payment, 'reference', o.reference,
    'business', (select value from restaurant.settings where key = 'business'), 'vat', (select value from restaurant.settings where key = 'vat'),
    'lines', (select coalesce(jsonb_agg(jsonb_build_object('name', i.name, 'qty', i.qty, 'price', i.price) order by i.id), '[]'::jsonb) from order_items i where i.order_id = o.id));
end $$;

-- ---------- tables and reservations ----------
create or replace function public.rest_reserve(p_token text, p_table_id bigint, p_customer text, p_phone text, p_party int, p_at text) returns void
language plpgsql security definer set search_path = restaurant, extensions, public, pg_catalog as $$
declare me staff; t dining_tables; at_ts timestamp; r record;
begin
  perform pg_advisory_xact_lock(727001);
  me := _me(p_token);
  if trim(coalesce(p_customer, '')) = '' then raise exception 'Enter the customer''s name.'; end if;
  at_ts := p_at::timestamp;
  if at_ts < (now() at time zone 'Africa/Nairobi') - interval '5 minutes' then raise exception 'That time has already passed.'; end if;
  select * into t from dining_tables where id = p_table_id;
  if not found then raise exception 'Choose a table.'; end if;
  if p_party > t.seats then raise exception '% only seats %.', t.name, t.seats; end if;
  for r in select "at" from reservations where table_id = p_table_id and status = 'booked' loop
    if abs(extract(epoch from (r."at"::timestamp - at_ts))) < 7200 then
      raise exception '% is already booked near that time (%).', t.name, left(r."at", 16);
    end if;
  end loop;
  insert into reservations(table_id, customer, phone, party, "at")
  values (p_table_id, trim(p_customer), trim(coalesce(p_phone, '')), p_party, to_char(at_ts, 'YYYY-MM-DD HH24:MI:SS'));
end $$;

create or replace function public.rest_reservation_status(p_token text, p_id bigint, p_status text) returns void
language plpgsql security definer set search_path = restaurant, extensions, public, pg_catalog as $$
declare me staff;
begin
  me := _me(p_token);
  if p_status not in ('seated', 'cancelled') then raise exception 'Choose seated or cancelled.'; end if;
  update reservations set status = p_status where id = p_id and status = 'booked';
end $$;

create or replace function public.rest_table_add(p_token text, p_name text, p_seats int) returns void
language plpgsql security definer set search_path = restaurant, extensions, public, pg_catalog as $$
declare me staff;
begin
  me := _me(p_token);
  perform _need(me, array['Manager']);
  if trim(coalesce(p_name, '')) = '' or coalesce(p_seats, 0) < 1 then raise exception 'Enter a name and number of seats.'; end if;
  insert into dining_tables(name, seats) values (trim(p_name), p_seats);
exception when unique_violation then raise exception 'That name already exists.';
end $$;

-- ---------- menu and stock (managers) ----------
create or replace function public.rest_menu_add(p_token text, p_name text, p_category text, p_price double precision) returns void
language plpgsql security definer set search_path = restaurant, extensions, public, pg_catalog as $$
declare me staff;
begin
  me := _me(p_token);
  perform _need(me, array['Manager']);
  if trim(coalesce(p_name, '')) = '' or coalesce(p_price, -1) < 0 then raise exception 'Enter a name and a price.'; end if;
  insert into menu(name, category, price) values (trim(p_name), p_category, p_price);
exception when unique_violation then raise exception 'That name already exists.';
end $$;

create or replace function public.rest_menu_edit(p_token text, p_id bigint, p_price double precision, p_active int) returns void
language plpgsql security definer set search_path = restaurant, extensions, public, pg_catalog as $$
declare me staff;
begin
  me := _me(p_token);
  perform _need(me, array['Manager']);
  if coalesce(p_price, -1) < 0 then raise exception 'Enter a price.'; end if;
  update menu set price = p_price, active = case when p_active = 0 then 0 else 1 end where id = p_id;
end $$;

create or replace function public.rest_stock_add(p_token text, p_name text, p_unit text, p_qty double precision, p_level double precision) returns void
language plpgsql security definer set search_path = restaurant, extensions, public, pg_catalog as $$
declare me staff; sid bigint;
begin
  perform pg_advisory_xact_lock(727001);
  me := _me(p_token);
  perform _need(me, array['Manager']);
  if trim(coalesce(p_name, '')) = '' then raise exception 'Enter a name.'; end if;
  insert into stock(name, unit, qty, reorder_level) values (trim(p_name), p_unit, 0, coalesce(p_level, 0)) returning id into sid;
  perform _move(sid, coalesce(p_qty, 0), 'Opening balance', me.name);
exception when unique_violation then raise exception 'That name already exists.';
end $$;

create or replace function public.rest_stock_level(p_token text, p_id bigint, p_level double precision) returns void
language plpgsql security definer set search_path = restaurant, extensions, public, pg_catalog as $$
declare me staff;
begin
  me := _me(p_token);
  perform _need(me, array['Manager']);
  update stock set reorder_level = greatest(coalesce(p_level, 0), 0) where id = p_id;
end $$;

create or replace function public.rest_stock_move(p_token text, p_stock_id bigint, p_direction text, p_reason text, p_qty double precision, p_note text) returns void
language plpgsql security definer set search_path = restaurant, extensions, public, pg_catalog as $$
declare me staff;
begin
  perform pg_advisory_xact_lock(727001);
  me := _me(p_token);
  perform _need(me, array['Manager']);
  if p_direction = 'In' and p_reason in ('Purchase', 'Return to store', 'Count correction (more)') then
    null;
  elsif p_direction = 'Out' and p_reason in ('Kitchen use', 'Waste / spoilage', 'Return to supplier', 'Count correction (less)') then
    null;
  else
    raise exception 'Choose a reason.';
  end if;
  if round(coalesce(p_qty, 0)::numeric, 3) <= 0 then raise exception 'Enter a quantity above zero.'; end if;
  perform _move(p_stock_id, case when p_direction = 'In' then p_qty else -p_qty end, p_reason, me.name, p_note);
end $$;

create or replace function public.rest_recipe(p_token text, p_menu_id bigint, p_stock_id bigint, p_qty double precision) returns void
language plpgsql security definer set search_path = restaurant, extensions, public, pg_catalog as $$
declare me staff;
begin
  me := _me(p_token);
  perform _need(me, array['Manager']);
  if coalesce(p_qty, 0) <= 0 then
    delete from recipe where menu_id = p_menu_id and stock_id = p_stock_id;
  else
    insert into recipe values (p_menu_id, p_stock_id, p_qty)
    on conflict (menu_id, stock_id) do update set qty = excluded.qty;
  end if;
end $$;

create or replace function public.rest_moves(p_token text, p_from text, p_to text) returns jsonb
language plpgsql security definer set search_path = restaurant, extensions, public, pg_catalog as $$
declare me staff;
begin
  me := _me(p_token);
  perform _need(me, array['Manager']);
  return jsonb_build_object(
    'summary', (select coalesce(jsonb_agg(to_jsonb(z) order by z.name), '[]'::jsonb) from (
        select s.name, s.unit,
          round(coalesce(sum(case when substr(m.at, 1, 10) < p_from then m.qty end), 0)::numeric, 3) as opening,
          round(coalesce(sum(case when substr(m.at, 1, 10) between p_from and p_to and m.qty > 0 then m.qty end), 0)::numeric, 3) as qty_in,
          round(coalesce(sum(case when substr(m.at, 1, 10) between p_from and p_to and m.qty < 0 then -m.qty end), 0)::numeric, 3) as qty_out,
          round(coalesce(sum(case when substr(m.at, 1, 10) <= p_to then m.qty end), 0)::numeric, 3) as closing
        from stock s join stock_moves m on m.stock_id = s.id group by s.id) z),
    'moves', (select coalesce(jsonb_agg(to_jsonb(y) order by y.id desc), '[]'::jsonb) from (
        select m.id, m.at, s.name, m.reason, m.qty, m.balance, s.unit, m.staff_name, m.note
        from stock_moves m join stock s on s.id = m.stock_id
        where substr(m.at, 1, 10) between p_from and p_to order by m.id desc limit 1000) y));
end $$;

-- ---------- reports, staff, settings (managers) ----------
create or replace function public.rest_report(p_token text, p_from text, p_to text) returns jsonb
language plpgsql security definer set search_path = restaurant, extensions, public, pg_catalog as $$
declare me staff;
begin
  me := _me(p_token);
  perform _need(me, array['Manager']);
  return jsonb_build_object(
    'orders', (select coalesce(jsonb_agg(jsonb_build_object('id', o.id, 'closed', o.closed, 'staff', o.staff_name, 'method', o.payment,
                'reference', o.reference, 'total', o.total) order by o.closed, o.id), '[]'::jsonb)
               from orders o where o.status = 'paid' and substr(o.closed, 1, 10) between p_from and p_to),
    'items', (select coalesce(jsonb_agg(to_jsonb(x) order by x.sold desc), '[]'::jsonb) from (
        select i.name, sum(i.qty) as sold, sum(i.qty * i.price) as kes
        from order_items i join orders o on o.id = i.order_id
        where o.status = 'paid' and substr(o.closed, 1, 10) between p_from and p_to group by i.name) x));
end $$;

create or replace function public.rest_staff_add(p_token text, p_name text, p_role text, p_pin text) returns void
language plpgsql security definer set search_path = restaurant, extensions, public, pg_catalog as $$
declare me staff;
begin
  me := _me(p_token);
  perform _need(me, array['Manager']);
  if trim(coalesce(p_name, '')) = '' then raise exception 'Enter a name.'; end if;
  if p_role not in ('Manager', 'Cashier', 'Waiter') then raise exception 'Choose a role.'; end if;
  perform _pin_ok(p_pin);
  insert into staff(name, role, pin_hash, salt, pin_crypt) values (trim(p_name), p_role, 'new-app', '00', crypt(p_pin, gen_salt('bf', 8)));
exception when unique_violation then raise exception 'That name already exists.';
end $$;

create or replace function public.rest_staff_edit(p_token text, p_id bigint, p_role text, p_active int, p_new_pin text) returns void
language plpgsql security definer set search_path = restaurant, extensions, public, pg_catalog as $$
declare me staff; cur staff;
begin
  me := _me(p_token);
  perform _need(me, array['Manager']);
  select * into cur from staff where id = p_id;
  if not found then raise exception 'That person no longer exists.'; end if;
  if p_role not in ('Manager', 'Cashier', 'Waiter') then raise exception 'Choose a role.'; end if;
  if cur.role = 'Manager' and cur.active = 1 and (p_role <> 'Manager' or p_active = 0)
     and not exists (select 1 from staff where role = 'Manager' and active = 1 and id <> p_id) then
    raise exception 'Keep at least one active manager.';
  end if;
  update staff set role = p_role, active = case when p_active = 0 then 0 else 1 end where id = p_id;
  if p_active = 0 then delete from sessions where staff_id = p_id; end if;
  if coalesce(p_new_pin, '') <> '' then
    perform _pin_ok(p_new_pin);
    delete from logins where staff_id = p_id;
    delete from sessions where staff_id = p_id and staff_id <> me.id;
    update staff set pin_crypt = crypt(p_new_pin, gen_salt('bf', 8)), pin_hash = 'new-app', salt = '00' where id = p_id;
  end if;
end $$;

create or replace function public.rest_staff_delete(p_token text, p_id bigint) returns void
language plpgsql security definer set search_path = restaurant, extensions, public, pg_catalog as $$
declare me staff; cur staff;
begin
  me := _me(p_token);
  perform _need(me, array['Manager']);
  if p_id = me.id then raise exception 'You cannot delete yourself. Ask another manager.'; end if;
  select * into cur from staff where id = p_id;
  if not found then raise exception 'That person was already deleted.'; end if;
  if cur.role = 'Manager' and cur.active = 1 and not exists (select 1 from staff where role = 'Manager' and active = 1 and id <> p_id) then
    raise exception 'Keep at least one active manager.';
  end if;
  update orders set staff_id = null where staff_id = p_id;
  delete from logins where staff_id = p_id;
  delete from staff where id = p_id;
end $$;

create or replace function public.rest_settings(p_token text, p_business text, p_vat text) returns void
language plpgsql security definer set search_path = restaurant, extensions, public, pg_catalog as $$
declare me staff;
begin
  me := _me(p_token);
  perform _need(me, array['Manager']);
  if trim(coalesce(p_business, '')) = '' then raise exception 'Enter the restaurant name.'; end if;
  if coalesce(p_vat, '') !~ '^\d{1,2}(\.\d+)?$' then raise exception 'VAT must be a number from 0 to 99 (0 if not VAT registered).'; end if;
  insert into restaurant.settings values ('business', trim(p_business)) on conflict (key) do update set value = excluded.value;
  insert into restaurant.settings values ('vat', p_vat) on conflict (key) do update set value = excluded.value;
end $$;

-- ---------- who may call what ----------
do $$ declare f regprocedure; begin
  for f in select p.oid::regprocedure from pg_proc p where p.pronamespace = 'public'::regnamespace and p.proname like 'rest\_%' loop
    execute format('revoke all on function %s from public', f);
    execute format('grant execute on function %s to anon, authenticated', f);
  end loop;
end $$;

notify pgrst, 'reload schema';
