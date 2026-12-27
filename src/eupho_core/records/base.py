"""只在首次收件或从无记录表的版本升级时调用；不根据记录缺失推断需要补建。"""

from uuid import uuid7

from psycopg import Connection
from psycopg.rows import DictRow

from ..common import SERVER_VERSION
from ..raw_data.models import RawData


def insert_base(conn: Connection[DictRow], raw: RawData) -> None:
    # 只陈述收到了什么，不解读文件，不把文件名、备注或其他私有元数据复制给记录读者。
    label = {
        "audio": "录音",
        "location": "定位",
        "app_activity": "应用使用情况",
        "agent_conversation": "Agent 对话",
    }.get(raw.type, raw.type)
    conn.execute(
        """INSERT INTO records (
            user_id, id, raw_data_id, producer, producer_version, revision,
            started_at, ended_at, timezone, type, evidence, content
        ) VALUES (%s, %s, %s, 'eupho.core.main', %s, %s, %s, %s, %s, 'base', 'observed', %s)""",
        (
            raw.user_id,
            uuid7(),
            raw.id,
            SERVER_VERSION,
            uuid7(),
            raw.started_at,
            raw.ended_at,
            raw.timezone,
            f"记录了一份{label}数据。",
        ),
    )
