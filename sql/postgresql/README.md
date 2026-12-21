# PostgreSQL 初始化

`001_init.sql` 是当前版本的完整建表脚本，由 `lgagent/utils/session/postgres.py` 中的 SQLAlchemy 模型生成。

- `sessions` 保存会话身份、负责该会话的 `author`、轮次和状态。直接父会话由 `parent_session_pk` 引用。同一父会话和 `author` 只能对应一个子会话。
- `session_inbox` 按父会话主键和递增的消息 ID 排序，保留完整事件。仅 `consumed_at IS NULL` 的记录参与排队并进入部分索引。设置消费时间和写入父历史在同一事务中完成。已消费记录不会自动清理。
- `session_events`：保存会话事件，使用 `(session_pk, seq)` 作为主键，`session_pk` 外键关联 `sessions.id`，`payload` 使用 `JSONB`。`author` 保存事件关联的 Agent 名称。

时间字段使用 `TIMESTAMP WITH TIME ZONE`，创建时间默认由数据库生成。`sessions.updated_at` 的后续刷新由会话服务负责；事件顺序由 `seq` 决定。

## 执行初始化

数据库需预先存在，执行账号需在目标 schema 中有建表权限。表创建在连接的 `search_path` 选中的 schema 中，通常为 `public`。在项目根目录使用 `psql` 执行，以下为本机连接示例：

```powershell
$env:DATABASE_URL = "postgresql+asyncpg://postgres@127.0.0.1:5432/postgres"
$postgresUrl = $env:DATABASE_URL -replace '^postgresql\+asyncpg://', 'postgresql://'
psql --dbname="$postgresUrl" --set=ON_ERROR_STOP=1 --file=sql/postgresql/001_init.sql
```

应用使用的 `postgresql+asyncpg://` 地址需转换为 `psql` 支持的 `postgresql://` 地址，如上所示。脚本在一个事务内创建三张表及索引，执行失败时整体回滚；适用于尚未创建这些表的数据库。

完成初始化后再启动 worker。也可以使用根 README 中的 `PostgresSessionService.initialize()` 初始化，两种方式任选一种。

## 更新初始化脚本

当前项目按初始化方式维护表结构。调整结构时，先修改 `lgagent/utils/session/postgres.py` 中的模型，再重新生成 `001_init.sql`。

安装 `.[postgres]` 后，在项目根目录执行以下 PowerShell 命令。生成过程只编译模型，不连接数据库：

```powershell
@'
from pathlib import Path

from sqlalchemy.dialects.postgresql import dialect
from sqlalchemy.schema import CreateIndex, CreateTable

from lgagent.utils.session.postgres import Base


def ddl(statement):
    compiled = str(statement.compile(dialect=dialect())).strip().expandtabs(4)
    return "\n".join(line.rstrip() for line in compiled.splitlines()) + ";"


lines = [
    "-- Initial PostgreSQL schema for LGAgent.",
    "-- Generated from lgagent/utils/session/postgres.py (SQLAlchemy metadata).",
    "",
    "BEGIN;",
]
for table in Base.metadata.sorted_tables:
    lines.extend(["", ddl(CreateTable(table))])
    lines.extend(ddl(CreateIndex(index)) for index in sorted(table.indexes, key=lambda item: item.name))
lines.extend(["", "COMMIT;", ""])
Path("sql/postgresql/001_init.sql").write_text("\n".join(lines), encoding="utf-8")
'@ | python -
```
