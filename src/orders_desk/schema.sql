-- Orders desk: several companies share these tables, and the database itself keeps them apart.
--
-- Three roles, created by db.install(). Their real names carry a suffix, so that two desks on one server do not meet:
--   orders_app      what the web server uses. Owns nothing, cannot bypass row level security.
--   orders_guard    owns the few functions below that have to look past row level security. Nobody can log in as it.
--   orders_auditor  read only, for the review. It sees everything, so a result never depends on the server's own view.

REVOKE ALL ON SCHEMA public FROM PUBLIC;
CREATE SCHEMA app;
GRANT USAGE ON SCHEMA app TO orders_app, orders_guard, orders_auditor;

CREATE TABLE app.companies (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name        text NOT NULL,
    last_number integer NOT NULL DEFAULT 100
);

CREATE TABLE app.users (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email         text NOT NULL UNIQUE CHECK (email = lower(email)),
    name          text NOT NULL,
    password_hash text NOT NULL
);

-- Roles and what they may do are data, not code. A role that may send orders also has to be allowed to edit drafts.
CREATE TABLE app.permissions (name text PRIMARY KEY, grantable boolean NOT NULL);
CREATE TABLE app.roles (name text PRIMARY KEY);
CREATE TABLE app.role_permissions (
    role       text REFERENCES app.roles,
    permission text REFERENCES app.permissions,
    PRIMARY KEY (role, permission)
);

CREATE TABLE app.memberships (
    company_id uuid REFERENCES app.companies,
    user_id    uuid REFERENCES app.users,
    role       text NOT NULL REFERENCES app.roles,
    active     boolean NOT NULL DEFAULT true,
    -- Goes up with every change, so that somebody with an older page cannot bring back what was withdrawn meanwhile.
    version    integer NOT NULL DEFAULT 1,
    PRIMARY KEY (company_id, user_id)
);

-- A permission for one person in one company, on top of the role.
CREATE TABLE app.membership_grants (
    company_id uuid,
    user_id    uuid,
    permission text NOT NULL REFERENCES app.permissions,
    PRIMARY KEY (company_id, user_id, permission),
    FOREIGN KEY (company_id, user_id) REFERENCES app.memberships
);

CREATE TABLE app.sessions (
    token_hash bytea PRIMARY KEY CHECK (length(token_hash) = 32),
    user_id    uuid NOT NULL REFERENCES app.users,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL
);

CREATE TABLE app.orders (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id     uuid NOT NULL REFERENCES app.companies,
    number         integer NOT NULL,
    customer       text NOT NULL CHECK (length(customer) BETWEEN 1 AND 120),
    note           text NOT NULL DEFAULT '' CHECK (length(note) <= 500),
    amount_cents   bigint NOT NULL CHECK (amount_cents BETWEEN 1 AND 100000000),
    refunded_cents bigint NOT NULL DEFAULT 0,
    status         text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'sent', 'closed')),
    version        integer NOT NULL DEFAULT 1,
    created_by     uuid NOT NULL REFERENCES app.users,
    updated_at     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (company_id, number),
    UNIQUE (company_id, id),
    -- Whatever the server does, no more money goes back than came in. The amount is fixed once the order is sent.
    CONSTRAINT refund_within_amount CHECK (refunded_cents BETWEEN 0 AND amount_cents)
);

CREATE TABLE app.refunds (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id   uuid NOT NULL,
    order_id     uuid NOT NULL,
    amount_cents bigint NOT NULL CHECK (amount_cents > 0),
    reason       text NOT NULL CHECK (length(reason) BETWEEN 1 AND 200),
    request_key  text NOT NULL CHECK (length(request_key) BETWEEN 8 AND 64),
    created_by   uuid NOT NULL REFERENCES app.users,
    created_at   timestamptz NOT NULL DEFAULT now(),
    -- The pair, so a refund cannot belong to one company and its order to another.
    FOREIGN KEY (company_id, order_id) REFERENCES app.orders (company_id, id),
    UNIQUE (company_id, order_id, request_key)
);

-- Who did what, in the order in which it took effect. Written by triggers only.
CREATE TABLE app.events (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    company_id uuid NOT NULL REFERENCES app.companies,
    actor_id   uuid NOT NULL REFERENCES app.users,
    kind       text NOT NULL,
    order_id   uuid,
    member_id  uuid,
    detail     jsonb NOT NULL DEFAULT '{}',
    at         timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX ON app.events (company_id, id);

-- Who is asking ------------------------------------------------------------------------------------------------------
-- The server names a session, never a user. Who it belongs to, and whether it is still valid, is decided here.

CREATE FUNCTION app.current_user_id() RETURNS uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = '' AS $$
    SELECT user_id FROM app.sessions
    WHERE token_hash = decode(nullif(current_setting('app.session', true), ''), 'hex') AND expires_at > clock_timestamp()
$$;

/* The companies in which the current user has a permission right now. */
CREATE FUNCTION app.companies_with(wanted text) RETURNS SETOF uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = '' AS $$
    SELECT m.company_id FROM app.memberships m
    WHERE m.user_id = app.current_user_id() AND m.active AND (
        EXISTS (SELECT FROM app.role_permissions r WHERE r.role = m.role AND r.permission = wanted)
        OR EXISTS (SELECT FROM app.membership_grants g
                   WHERE g.company_id = m.company_id AND g.user_id = m.user_id AND g.permission = wanted))
$$;

/*
 * The same question before a write. It also holds the session and the membership until the transaction ends. Signing out
 * and a change of permissions therefore wait for writes that have been decided already, and once they have taken effect
 * no other write can.
 */
CREATE FUNCTION app.may_write(company uuid, wanted text) RETURNS boolean
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = '' AS $$
BEGIN
    PERFORM FROM app.sessions
    WHERE token_hash = decode(nullif(current_setting('app.session', true), ''), 'hex') AND expires_at > clock_timestamp() FOR KEY SHARE;
    IF NOT FOUND THEN
        RETURN false;
    END IF;
    PERFORM FROM app.memberships WHERE company_id = company AND user_id = app.current_user_id() AND active FOR SHARE;
    RETURN FOUND AND company IN (SELECT app.companies_with(wanted));
END
$$;

/*
 * May the current user change members? One change at a time in each company: without that, two owners who change each other
 * would each hold what the other one waits for.
 */
CREATE FUNCTION app.may_manage(company uuid) RETURNS boolean
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = '' AS $$
BEGIN
    IF company NOT IN (SELECT app.companies_with('members.manage')) THEN
        RETURN false;
    END IF;
    PERFORM app.one_at_a_time(company);
    RETURN app.may_write(company, 'members.manage');
END
$$;

CREATE FUNCTION app.one_at_a_time(company uuid) RETURNS void
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = '' AS $$
    SELECT pg_advisory_xact_lock(hashtextextended('members ' || company, 0))
$$;

CREATE FUNCTION app.login_record(address text) RETURNS TABLE (user_id uuid, password_hash text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = '' AS $$
    SELECT id, password_hash FROM app.users WHERE email = lower(address)
$$;

CREATE FUNCTION app.start_session(owner uuid, token_hash bytea, minutes integer) RETURNS void
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = '' AS $$
    DELETE FROM app.sessions WHERE expires_at < clock_timestamp();
    INSERT INTO app.sessions (token_hash, user_id, expires_at)
    VALUES (token_hash, owner, clock_timestamp() + make_interval(mins => minutes));
$$;

/* Ends only the session it is called from. */
CREATE FUNCTION app.end_session() RETURNS void
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = '' AS $$
    DELETE FROM app.sessions WHERE token_hash = decode(nullif(current_setting('app.session', true), ''), 'hex')
$$;

-- What a write means -------------------------------------------------------------------------------------------------

CREATE FUNCTION app.order_created() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
BEGIN
    UPDATE app.companies SET last_number = last_number + 1 WHERE id = NEW.company_id RETURNING last_number INTO NEW.number;
    NEW.status := 'draft';
    NEW.version := 1;
    NEW.refunded_cents := 0;
    NEW.created_by := app.current_user_id();
    RETURN NEW;
END
$$;

CREATE FUNCTION app.order_changed() RETURNS trigger
LANGUAGE plpgsql SET search_path = '' AS $$
BEGIN
    IF OLD.status = 'closed' THEN
        RAISE EXCEPTION 'order_closed' USING ERRCODE = 'check_violation';
    ELSIF NEW.status IS DISTINCT FROM OLD.status AND (OLD.status, NEW.status) <> ('draft', 'sent') THEN
        RAISE EXCEPTION 'status_not_allowed' USING ERRCODE = 'check_violation';
    ELSIF NEW.status IS DISTINCT FROM OLD.status AND NOT (NEW.company_id IN (SELECT app.companies_with('orders.send'))) THEN
        RAISE EXCEPTION 'send_not_allowed' USING ERRCODE = 'insufficient_privilege';
    ELSIF OLD.status = 'sent' AND NEW.amount_cents <> OLD.amount_cents THEN
        -- Otherwise whoever may edit and refund could raise the amount first and pay out more than was ever charged.
        RAISE EXCEPTION 'amount_is_fixed' USING ERRCODE = 'check_violation';
    END IF;
    NEW.version := OLD.version + 1;
    NEW.updated_at := clock_timestamp();
    RETURN NEW;
END
$$;

CREATE FUNCTION app.refund_created() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
BEGIN
    NEW.created_by := app.current_user_id();
    RETURN NEW;
END
$$;

/* After the insert, so a repeated request that inserts nothing also changes nothing. */
CREATE FUNCTION app.refund_booked() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
BEGIN
    -- Locks the order. The constraint on the order refuses the total, not the server's arithmetic.
    UPDATE app.orders SET refunded_cents = refunded_cents + NEW.amount_cents
    WHERE company_id = NEW.company_id AND id = NEW.order_id AND status = 'sent';
    IF NOT FOUND THEN
        RAISE EXCEPTION 'refund_needs_sent_order' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END
$$;

CREATE FUNCTION app.order_event() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
DECLARE
    what text := 'order_edited';
BEGIN
    IF TG_OP = 'INSERT' THEN
        what := 'order_created';
    ELSIF NEW.refunded_cents <> OLD.refunded_cents THEN
        what := 'order_refunded';
    ELSIF NEW.status <> OLD.status THEN
        what := 'order_sent';
    END IF;
    INSERT INTO app.events (company_id, actor_id, kind, order_id, detail)
    VALUES (NEW.company_id, app.current_user_id(), what, NEW.id,
            jsonb_build_object('version', NEW.version, 'amount_cents', NEW.amount_cents, 'refunded_cents', NEW.refunded_cents));
    RETURN NULL;
END
$$;

/* A company keeps at least one owner, also when two of them step down at the same moment. */
CREATE FUNCTION app.member_changed() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
BEGIN
    PERFORM app.one_at_a_time(OLD.company_id);
    IF OLD.role = 'owner' AND OLD.active AND NOT (NEW.role = 'owner' AND NEW.active) AND NOT EXISTS (
        SELECT FROM app.memberships
        WHERE company_id = OLD.company_id AND user_id <> OLD.user_id AND role = 'owner' AND active
    ) THEN
        RAISE EXCEPTION 'last_owner' USING ERRCODE = 'check_violation';
    END IF;
    NEW.version := OLD.version + 1;
    RETURN NEW;
END
$$;

CREATE FUNCTION app.member_event() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
BEGIN
    INSERT INTO app.events (company_id, actor_id, kind, member_id, detail)
    VALUES (NEW.company_id, app.current_user_id(), 'member_changed', NEW.user_id,
            jsonb_build_object('role', NEW.role, 'active', NEW.active));
    RETURN NULL;
END
$$;

CREATE FUNCTION app.grant_changed() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
DECLARE
    line app.membership_grants := CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
BEGIN
    PERFORM FROM app.memberships WHERE company_id = line.company_id AND user_id = line.user_id FOR UPDATE;
    IF TG_OP = 'INSERT' AND NOT (SELECT grantable FROM app.permissions WHERE name = line.permission) THEN
        RAISE EXCEPTION 'not_grantable' USING ERRCODE = 'check_violation';
    END IF;
    INSERT INTO app.events (company_id, actor_id, kind, member_id, detail)
    VALUES (line.company_id, app.current_user_id(),
            CASE WHEN TG_OP = 'DELETE' THEN 'permission_withdrawn' ELSE 'permission_granted' END,
            line.user_id, jsonb_build_object('permission', line.permission));
    RETURN line;
END
$$;

CREATE TRIGGER created BEFORE INSERT ON app.orders FOR EACH ROW EXECUTE FUNCTION app.order_created();
CREATE TRIGGER changed BEFORE UPDATE ON app.orders FOR EACH ROW EXECUTE FUNCTION app.order_changed();
CREATE TRIGGER logged AFTER INSERT OR UPDATE ON app.orders FOR EACH ROW EXECUTE FUNCTION app.order_event();
CREATE TRIGGER created BEFORE INSERT ON app.refunds FOR EACH ROW EXECUTE FUNCTION app.refund_created();
CREATE TRIGGER booked AFTER INSERT ON app.refunds FOR EACH ROW EXECUTE FUNCTION app.refund_booked();
CREATE TRIGGER changed BEFORE UPDATE ON app.memberships FOR EACH ROW EXECUTE FUNCTION app.member_changed();
CREATE TRIGGER logged AFTER UPDATE ON app.memberships FOR EACH ROW EXECUTE FUNCTION app.member_event();
CREATE TRIGGER changed BEFORE INSERT OR DELETE ON app.membership_grants FOR EACH ROW EXECUTE FUNCTION app.grant_changed();

-- Functions are open to everybody by default. Close them all, then open what the server calls.
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA app FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.current_user_id(), app.companies_with(text), app.may_write(uuid, text), app.may_manage(uuid), app.login_record(text),
    app.start_session(uuid, bytea, integer), app.end_session() TO orders_app, orders_guard;

-- Who sees which rows ------------------------------------------------------------------------------------------------

GRANT SELECT ON app.companies, app.permissions, app.roles, app.role_permissions, app.memberships, app.membership_grants,
    app.orders, app.refunds, app.events TO orders_app;
GRANT SELECT (id, email, name) ON app.users TO orders_app;
-- Columns that are missing here, such as company_id, refunded_cents and version, cannot be set by the server at all.
GRANT INSERT (company_id, customer, note, amount_cents), UPDATE (customer, note, amount_cents, status) ON app.orders TO orders_app;
GRANT INSERT (company_id, order_id, amount_cents, reason, request_key) ON app.refunds TO orders_app;
GRANT UPDATE (role, active) ON app.memberships TO orders_app;
GRANT INSERT, DELETE ON app.membership_grants TO orders_app;

ALTER TABLE app.companies ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.users ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.memberships ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.membership_grants ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.orders ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.refunds ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.events ENABLE ROW LEVEL SECURITY;

CREATE POLICY members ON app.companies FOR SELECT TO orders_app
    USING (id IN (SELECT app.companies_with('orders.read')));

CREATE POLICY own ON app.memberships FOR SELECT TO orders_app
    USING (user_id = (SELECT app.current_user_id()) OR company_id IN (SELECT app.companies_with('members.read')));
CREATE POLICY manage ON app.memberships FOR UPDATE TO orders_app
    USING (company_id IN (SELECT app.companies_with('members.manage')))
    WITH CHECK (company_id IN (SELECT app.companies_with('members.manage')));

CREATE POLICY own ON app.membership_grants FOR SELECT TO orders_app
    USING (user_id = (SELECT app.current_user_id()) OR company_id IN (SELECT app.companies_with('members.read')));
CREATE POLICY give ON app.membership_grants FOR INSERT TO orders_app
    WITH CHECK (company_id IN (SELECT app.companies_with('members.manage')));
CREATE POLICY take ON app.membership_grants FOR DELETE TO orders_app
    USING (company_id IN (SELECT app.companies_with('members.manage')));

CREATE POLICY known ON app.users FOR SELECT TO orders_app
    USING (id = (SELECT app.current_user_id()) OR id IN (SELECT m.user_id FROM app.memberships m));

CREATE POLICY read ON app.orders FOR SELECT TO orders_app
    USING (company_id IN (SELECT app.companies_with('orders.read')));
CREATE POLICY create_draft ON app.orders FOR INSERT TO orders_app
    WITH CHECK (status = 'draft' AND company_id IN (SELECT app.companies_with('orders.edit_draft')));
CREATE POLICY change ON app.orders FOR UPDATE TO orders_app
    USING ((status = 'draft' AND company_id IN (SELECT app.companies_with('orders.edit_draft')))
        OR (status = 'sent' AND company_id IN (SELECT app.companies_with('orders.edit_sent'))))
    WITH CHECK ((status = 'draft' AND company_id IN (SELECT app.companies_with('orders.edit_draft')))
        OR (status = 'sent' AND (company_id IN (SELECT app.companies_with('orders.edit_sent'))
                                 OR company_id IN (SELECT app.companies_with('orders.send')))));

CREATE POLICY read ON app.refunds FOR SELECT TO orders_app
    USING (company_id IN (SELECT app.companies_with('orders.read')));
CREATE POLICY pay_back ON app.refunds FOR INSERT TO orders_app
    WITH CHECK (company_id IN (SELECT app.companies_with('orders.refund')));

CREATE POLICY read ON app.events FOR SELECT TO orders_app
    USING (company_id IN (SELECT app.companies_with(CASE WHEN member_id IS NULL THEN 'orders.read' ELSE 'members.read' END)));

-- What the guard's functions touch, and nothing more.
GRANT SELECT ON ALL TABLES IN SCHEMA app TO orders_guard, orders_auditor;
GRANT INSERT, DELETE ON app.sessions TO orders_guard;
GRANT UPDATE (expires_at) ON app.sessions TO orders_guard; -- to hold a session; no function changes one
GRANT INSERT ON app.events TO orders_guard;
GRANT UPDATE ON app.companies, app.memberships, app.orders TO orders_guard;
DO $$
DECLARE
    one regprocedure;
BEGIN
    FOR one IN SELECT oid FROM pg_proc WHERE pronamespace = 'app'::regnamespace AND prosecdef LOOP
        EXECUTE format('ALTER FUNCTION %s OWNER TO orders_guard', one);
    END LOOP;
END
$$;

INSERT INTO app.permissions (name, grantable) VALUES
    ('orders.read', true), ('orders.edit_draft', true), ('orders.send', true), ('orders.edit_sent', true),
    ('orders.refund', true), ('members.read', false), ('members.manage', false);
INSERT INTO app.roles VALUES ('owner'), ('manager'), ('staff');
INSERT INTO app.role_permissions
    SELECT 'owner', name FROM app.permissions
    UNION ALL SELECT 'manager', unnest(ARRAY['orders.read', 'orders.edit_draft', 'orders.send', 'orders.edit_sent', 'orders.refund', 'members.read'])
    UNION ALL SELECT 'staff', unnest(ARRAY['orders.read', 'orders.edit_draft', 'orders.send']);
