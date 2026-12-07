"""确定性 id：同一条原始数据每次算出的 id 都一样。

重扫时 ① 对已存在的数据返回旧 id（deduplicated）。如果 id 每次随机生成，同一批里其他记录
引用的会是这次新生成、实际没写进去的 id。所以 id 由「事件时间 + 去重键」确定地生成：
前 48 位是事件时间的毫秒数，其余随机位取自去重键的 SHA-256，版本位和变体位按 UUIDv7 设置。
"""

from __future__ import annotations

from ear_contract_primitives.ids import deterministic_id as deterministic_id
