from sqlalchemy import func, select, update

from backend.database.models import ArchivedAccountIdentity, User


def enforce_account_uniqueness(connection) -> None:
    users = User.__table__
    archives = ArchivedAccountIdentity.__table__
    identities = (
        (func.lower(users.c.email), "ux_users_email_normalized",
         "lower(email)", ("email", "email_verified", "email_otp_hash", "email_otp_expires_at"),
         {"email_verified": False}, (users.c.email_verified.desc(),)),
        (users.c.github_account_id, "ux_users_github_account_id", "github_account_id",
         ("github_account_id", "github_username", "github_avatar_url", "github_token"),
         {}, (users.c.github_token.is_not(None).desc(),)),
        (users.c.telegram_id, "ux_users_telegram_id", "telegram_id",
         ("telegram_id", "telegram_username", "telegram_avatar_url"), {}, ()),
    )
    # Preserve the local user IDs, projects and credentials. Never grant one
    # duplicate's linked providers or data to another duplicate.
    for identity, index, expression, fields, defaults, priority in identities:
        duplicates = connection.scalars(select(identity).where(identity.is_not(None)).group_by(identity)
                                        .having(func.count() > 1)).all()
        for value in duplicates:
            rows = connection.execute(select(users).where(identity == value)
                                      .order_by(*priority, users.c.id)).mappings().all()
            for row in rows[1:]:
                archived = {field: row[field] for field in fields if not field.startswith("email_otp")}
                connection.execute(archives.insert().values(user_id=row["id"], reason="duplicate", fields=archived))
                connection.execute(update(users).where(users.c.id == row["id"]).values(
                    {**dict.fromkeys(fields), **defaults},
                ))
        # A separate index name also covers legacy databases with a nonunique ix_users_* index.
        connection.exec_driver_sql(f"CREATE UNIQUE INDEX IF NOT EXISTS {index} ON users ({expression})")
