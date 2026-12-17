-- WiFiDog 认证服务端 - SQLite 纯结构 DDL（由 app.models 当前模型生成）
-- 共 18 张表；无业务数据。执行前请备份，生产升级优先使用应用自动迁移。
PRAGMA foreign_keys=OFF;
BEGIN TRANSACTION;

CREATE TABLE admin_audits (
	id INTEGER NOT NULL,
	admin_id INTEGER,
	username VARCHAR(64),
	action VARCHAR(64) NOT NULL,
	target_type VARCHAR(32),
	target_id VARCHAR(64),
	detail TEXT,
	ip VARCHAR(64),
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id)
);
CREATE INDEX ix_audit_admin ON admin_audits (admin_id);

CREATE TABLE admins (
	id INTEGER NOT NULL,
	username VARCHAR(64) NOT NULL,
	password_hash VARCHAR(255) NOT NULL,
	role VARCHAR(20),
	status INTEGER NOT NULL,
	token_version INTEGER NOT NULL,
	last_login_at DATETIME,
	last_login_ip VARCHAR(64),
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id)
);
CREATE UNIQUE INDEX ix_admins_username ON admins (username);

CREATE TABLE alipay_oauth_states (
	id INTEGER NOT NULL,
	state VARCHAR(96) NOT NULL,
	payload TEXT,
	used BOOLEAN NOT NULL,
	expire_at DATETIME NOT NULL,
	PRIMARY KEY (id)
);
CREATE UNIQUE INDEX ix_alipay_oauth_states_state ON alipay_oauth_states (state);

CREATE TABLE auth_logs (
	id INTEGER NOT NULL,
	user_id INTEGER,
	phone VARCHAR(20),
	gw_id VARCHAR(64),
	mac VARCHAR(32),
	ip VARCHAR(64),
	action VARCHAR(20),
	result VARCHAR(20),
	reason VARCHAR(255),
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id)
);
CREATE INDEX ix_auth_logs_gw_id ON auth_logs (gw_id);
CREATE INDEX ix_log_created ON auth_logs (created_at);

CREATE TABLE devices (
	id INTEGER NOT NULL,
	gw_id VARCHAR(64) NOT NULL,
	name VARCHAR(128),
	location VARCHAR(255),
	secret VARCHAR(128),
	device_id VARCHAR(128),
	status INTEGER NOT NULL,
	online INTEGER NOT NULL,
	last_seen_at DATETIME,
	last_ip VARCHAR(64),
	sys_uptime BIGINT,
	sys_memfree BIGINT,
	sys_load FLOAT,
	wifidog_uptime BIGINT,
	remark VARCHAR(255),
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id)
);
CREATE UNIQUE INDEX ix_devices_gw_id ON devices (gw_id);

CREATE TABLE ip_whitelist (
	id INTEGER NOT NULL,
	cidr VARCHAR(64) NOT NULL,
	note VARCHAR(255),
	status INTEGER NOT NULL,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id)
);
CREATE UNIQUE INDEX ix_ip_whitelist_cidr ON ip_whitelist (cidr);

CREATE TABLE kick_tasks (
	id INTEGER NOT NULL,
	user_id INTEGER,
	session_id INTEGER,
	mac VARCHAR(32),
	ip VARCHAR(64),
	gw_id VARCHAR(64),
	reason VARCHAR(64),
	status VARCHAR(16) NOT NULL,
	attempts INTEGER NOT NULL,
	last_error VARCHAR(255),
	next_retry_at DATETIME NOT NULL,
	done_at DATETIME,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id)
);
CREATE INDEX ix_kick_next ON kick_tasks (next_retry_at);
CREATE INDEX ix_kick_status ON kick_tasks (status);
CREATE INDEX ix_kick_tasks_gw_id ON kick_tasks (gw_id);
CREATE INDEX ix_kick_tasks_mac ON kick_tasks (mac);
CREATE INDEX ix_kick_tasks_session_id ON kick_tasks (session_id);
CREATE INDEX ix_kick_tasks_user_id ON kick_tasks (user_id);

CREATE TABLE mac_blacklist (
	id INTEGER NOT NULL,
	mac VARCHAR(32) NOT NULL,
	note VARCHAR(255),
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id)
);
CREATE UNIQUE INDEX ix_mac_blacklist_mac ON mac_blacklist (mac);

CREATE TABLE mac_whitelist (
	id INTEGER NOT NULL,
	mac VARCHAR(32) NOT NULL,
	note VARCHAR(255),
	status INTEGER NOT NULL,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id)
);
CREATE UNIQUE INDEX ix_mac_whitelist_mac ON mac_whitelist (mac);

CREATE TABLE orders (
	id INTEGER NOT NULL,
	order_no VARCHAR(64) NOT NULL,
	user_id INTEGER NOT NULL,
	plan_id INTEGER NOT NULL,
	plan_name VARCHAR(128),
	phone_snapshot VARCHAR(20),
	amount INTEGER NOT NULL,
	status INTEGER NOT NULL,
	pay_type VARCHAR(20),
	trade_no VARCHAR(128),
	paid_at DATETIME,
	expire_at DATETIME,
	refund_at DATETIME,
	refund_reason VARCHAR(255),
	refund_no VARCHAR(64),
	notify_id VARCHAR(128),
	alipay_trade_status VARCHAR(32),
	last_query_at DATETIME,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id)
);
CREATE UNIQUE INDEX ix_orders_order_no ON orders (order_no);
CREATE INDEX ix_orders_user ON orders (user_id);

CREATE TABLE payment_events (
	id INTEGER NOT NULL,
	channel VARCHAR(20) NOT NULL,
	event_type VARCHAR(32) NOT NULL,
	event_key VARCHAR(160) NOT NULL,
	order_no VARCHAR(64),
	trade_no VARCHAR(128),
	payload_hash VARCHAR(64),
	payload TEXT,
	status VARCHAR(32),
	note VARCHAR(255),
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id)
);
CREATE UNIQUE INDEX ix_payment_events_event_key ON payment_events (event_key);
CREATE INDEX ix_payment_events_order_no ON payment_events (order_no);

CREATE TABLE plans (
	id INTEGER NOT NULL,
	name VARCHAR(128) NOT NULL,
	type VARCHAR(20) NOT NULL,
	price INTEGER NOT NULL,
	original_price INTEGER NOT NULL,
	duration_minutes INTEGER,
	traffic_mb INTEGER,
	valid_days INTEGER,
	speed_limit_up INTEGER,
	speed_limit_down INTEGER,
	device_limit INTEGER,
	status INTEGER NOT NULL,
	sort INTEGER,
	description TEXT,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id)
);

CREATE TABLE sessions (
	id INTEGER NOT NULL,
	token VARCHAR(64) NOT NULL,
	user_id INTEGER NOT NULL,
	gw_id VARCHAR(64),
	mac VARCHAR(32),
	ip VARCHAR(64),
	status INTEGER NOT NULL,
	start_at DATETIME NOT NULL,
	stop_at DATETIME,
	last_update_at DATETIME NOT NULL,
	incoming_bytes BIGINT,
	outgoing_bytes BIGINT,
	down_mbps FLOAT,
	up_mbps FLOAT,
	last_rate_at DATETIME,
	auth_logged BOOLEAN NOT NULL,
	revoked BOOLEAN NOT NULL,
	user_agent VARCHAR(255),
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (token)
);
CREATE INDEX ix_sess_mac ON sessions (mac);
CREATE INDEX ix_sess_token ON sessions (token);
CREATE INDEX ix_sess_user ON sessions (user_id);
CREATE INDEX ix_sessions_gw_id ON sessions (gw_id);

CREATE TABLE settings (
	"key" VARCHAR(64) NOT NULL,
	value TEXT,
	updated_at DATETIME,
	PRIMARY KEY ("key")
);

CREATE TABLE sms_codes (
	id INTEGER NOT NULL,
	phone VARCHAR(20) NOT NULL,
	code VARCHAR(12) NOT NULL,
	purpose VARCHAR(20),
	ip VARCHAR(64),
	expire_at DATETIME NOT NULL,
	used BOOLEAN,
	attempts INTEGER NOT NULL,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id)
);
CREATE INDEX ix_sms_codes_phone ON sms_codes (phone);

CREATE TABLE subscription_orders (
	id INTEGER NOT NULL,
	order_id INTEGER NOT NULL,
	subscription_id INTEGER NOT NULL,
	plan_id INTEGER NOT NULL,
	granted_until DATETIME,
	granted_traffic_mb INTEGER,
	granted_speed_up INTEGER,
	granted_speed_down INTEGER,
	granted_device_limit INTEGER,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT ux_sub_order_order UNIQUE (order_id)
);
CREATE INDEX ix_sub_order_sub ON subscription_orders (subscription_id);
CREATE INDEX ix_subscription_orders_subscription_id ON subscription_orders (subscription_id);

CREATE TABLE subscriptions (
	id INTEGER NOT NULL,
	user_id INTEGER NOT NULL,
	plan_id INTEGER NOT NULL,
	plan_name VARCHAR(128),
	order_id INTEGER,
	start_at DATETIME NOT NULL,
	expire_at DATETIME,
	traffic_total_mb INTEGER,
	traffic_used_mb FLOAT,
	speed_limit_up INTEGER,
	speed_limit_down INTEGER,
	device_limit INTEGER,
	status INTEGER NOT NULL,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id)
);
CREATE INDEX ix_sub_user ON subscriptions (user_id);

CREATE TABLE users (
	id INTEGER NOT NULL,
	phone VARCHAR(20),
	username VARCHAR(64),
	password_hash VARCHAR(255),
	nickname VARCHAR(64),
	avatar VARCHAR(255),
	alipay_user_id VARCHAR(64),
	alipay_nickname VARCHAR(128),
	alipay_avatar VARCHAR(255),
	alipay_bound_at DATETIME,
	status INTEGER NOT NULL,
	balance INTEGER NOT NULL,
	mac VARCHAR(32),
	mac_updated_at DATETIME,
	mac_change_count INTEGER NOT NULL,
	device_change_limit INTEGER NOT NULL,
	device_change_window_start DATETIME,
	last_login_at DATETIME,
	last_login_ip VARCHAR(64),
	remark VARCHAR(255),
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id)
);
CREATE UNIQUE INDEX ix_users_alipay_user_id ON users (alipay_user_id);
CREATE UNIQUE INDEX ix_users_phone ON users (phone);
CREATE UNIQUE INDEX ix_users_username ON users (username);
COMMIT;
