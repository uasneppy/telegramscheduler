BEGIN TRANSACTION;
CREATE TABLE post_backups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            backup_name TEXT NOT NULL,
            backup_data TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(user_id, backup_name)
        );
CREATE TABLE post_batches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            batch_name TEXT NOT NULL,
            channel_id TEXT NOT NULL,
            status TEXT DEFAULT 'pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(user_id, batch_name)
        );
INSERT INTO "post_batches" VALUES(1,42,'b1','-1001','pending','2026-12-16 19:55:28');
CREATE TABLE posts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            file_path TEXT NOT NULL,
            description TEXT,
            scheduled_time TIMESTAMP,
            status TEXT DEFAULT 'pending',
            mode INTEGER NOT NULL,
            is_recurring BOOLEAN DEFAULT FALSE,
            recurring_interval_hours INTEGER DEFAULT NULL,
            recurring_end_date TIMESTAMP DEFAULT NULL,
            recurring_count INTEGER DEFAULT NULL,
            recurring_posted_count INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            posted_at TIMESTAMP NULL,
            cleanup_date TIMESTAMP NULL
        , channel_id TEXT, media_type TEXT DEFAULT "photo", retry_count INTEGER DEFAULT 0, last_retry_at TEXT, failure_reason TEXT, media_bundle_json TEXT, caption_entities TEXT, batch_id INTEGER REFERENCES post_batches(id), sort_key INTEGER, deleted_from_status TEXT, posted_chat_id INTEGER, posted_message_id INTEGER, posted_message_ids_json TEXT, recurring_slot_time TIMESTAMP, backup_key TEXT);
INSERT INTO "posts" VALUES(1,42,'/data/uploads/a.jpg','hello',NULL,'pending',1,0,NULL,NULL,NULL,0,'2026-12-16 19:55:28',NULL,NULL,'-1001','photo',0,NULL,NULL,NULL,'[{"type": "bold", "offset": 0, "length": 5}]',NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL);
INSERT INTO "posts" VALUES(2,42,'/data/uploads/b.jpg',NULL,NULL,'pending',1,0,NULL,NULL,NULL,0,'2026-12-16 19:55:28',NULL,NULL,'-1001','album',0,NULL,NULL,'[{"file_path": "/data/uploads/b.jpg", "media_type": "photo"}, {"file_path": "/data/uploads/c.mp4", "media_type": "video"}]',NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL);
INSERT INTO "posts" VALUES(3,42,'/data/uploads/d.jpg',NULL,'2026-12-20T10:00:00+02:00','pending',1,1,24,NULL,NULL,0,'2026-12-16 19:55:28',NULL,NULL,'-1001','photo',0,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL);
INSERT INTO "posts" VALUES(4,42,'/data/uploads/e.jpg',NULL,NULL,'pending',1,0,NULL,NULL,NULL,0,'2026-12-16 19:55:28',NULL,NULL,'-1001','photo',0,NULL,NULL,NULL,NULL,1,NULL,NULL,NULL,NULL,NULL,NULL,NULL);
CREATE TABLE scheduling_config (
            user_id INTEGER PRIMARY KEY,
            start_hour INTEGER DEFAULT 10,
            end_hour INTEGER DEFAULT 20,
            interval_hours INTEGER DEFAULT 2,
            reminder_enabled BOOLEAN DEFAULT TRUE,
            reminder_threshold INTEGER DEFAULT 5,
            last_reminder_sent TEXT DEFAULT NULL,
            notify_mode TEXT DEFAULT 'all',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
CREATE TABLE schema_meta (
            key TEXT PRIMARY KEY,
            value TEXT
        );
INSERT INTO "schema_meta" VALUES('dt_normalized_v1','done');
CREATE TABLE user_channels (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            channel_id TEXT NOT NULL,
            channel_name TEXT NOT NULL,
            is_default BOOLEAN DEFAULT FALSE,
            is_active BOOLEAN DEFAULT TRUE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, signature TEXT,
            UNIQUE(user_id, channel_id)
        );
INSERT INTO "user_channels" VALUES(1,42,'-1001','Alpha',0,1,'2026-12-16 19:55:28',NULL);
CREATE TABLE user_sessions (
            user_id INTEGER PRIMARY KEY,
            current_mode TEXT DEFAULT 'idle',
            session_data TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
CREATE TABLE web_login_tokens (
            token_hash TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            expires_at TEXT NOT NULL,
            used_at TEXT
        );
CREATE TABLE web_sessions (
            session_hash TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        );
CREATE TRIGGER posts_keep_recurring_slot
        AFTER UPDATE OF scheduled_time ON posts
        WHEN NEW.is_recurring
             AND OLD.scheduled_time IS NOT NULL
             AND NEW.scheduled_time IS NOT OLD.scheduled_time
             AND OLD.recurring_slot_time IS NULL
             AND NEW.recurring_slot_time IS NULL
        BEGIN
            UPDATE posts SET recurring_slot_time = OLD.scheduled_time WHERE id = NEW.id;
        END;
CREATE INDEX idx_posts_user_backup_key ON posts(user_id, backup_key);
CREATE INDEX idx_posts_status_sched ON posts(status, scheduled_time);
CREATE INDEX idx_posts_user_status ON posts(user_id, status);
CREATE INDEX idx_posts_batch ON posts(batch_id);
CREATE INDEX idx_posts_channel ON posts(channel_id);
DELETE FROM "sqlite_sequence";
INSERT INTO "sqlite_sequence" VALUES('user_channels',1);
INSERT INTO "sqlite_sequence" VALUES('post_batches',1);
INSERT INTO "sqlite_sequence" VALUES('posts',5);
COMMIT;
