# 数据存储与一致性

Core 把结构化数据放在私有 PostgreSQL 中，原件按文件保存。一次上传需要同时处理这两种存储；客户端只有收到成功回执，才能确认服务器已经持久化该副本。操作步骤见[备份、升级与恢复](../guide/backup.md)。

## 实例身份与写入资格

[服务入口](../../src/eupho_core/tenon.py)接收宿主配置和路径，[私有集群](../../src/eupho_core/cluster.py)负责生命周期。[数据库](../../src/eupho_core/database.py)按[基础表](../../src/eupho_core/sql/schema.sql)、[记录](../../src/eupho_core/sql/records.sql)、[处理任务](../../src/eupho_core/sql/processing.sql)、[模块授权](../../src/eupho_core/sql/apps.sql)、[个人设置](../../src/eupho_core/sql/settings.sql)、[实例动态设置](../../src/eupho_core/sql/admin_settings.sql)和[部分成功迁移](../../src/eupho_core/sql/partial_results.sql)初始化独立的 Eupho v3 存储。内部命名锁使用 `eupho.*`。真实服务通过 `db.writer()` 持有实例会话锁，各业务连接复核身份和写入资格。不得并行启动另一个写者来接管队列。

PostgreSQL 保存实例身份、用户、会话摘要、采集字段、记录、记录格式、任务、角色、账号授权及个人业务设置。App 私有数据库另由模块持久化。[实例表](../../src/eupho_core/sql/schema.sql) `eupho_instance` 保存存储版本和实例 ID；原件目录下的 `.eupho-instance` 必须与该 ID 一致。不要在线切换挂载、重置用户编号、单独替换数据库或改动原件。恢复时按[成套备份步骤](../guide/backup.md)核对。

只有完全空的数据根才进入初始化流程。管理员凭据先校验，再建集群；初始化完成标志和首位管理员一起提交。已有库由受管启动执行支持的版本迁移，数据库与原件目录的身份不符时拒绝打开。首次初始化中断留下的标记不代表事务已完成，不能仅凭标记判断成功。

## 一次上传何时算成功

[上传实现](../../src/eupho_core/raw_data/storage.py)先独立计算大小和 SHA-256，同步临时文件，再在数据库事务中按账号和 ID 争取唯一记录。首次写入时在同一事务中创建基础记录。以硬链接发布原件且不覆盖，目录同步后才提交事务、返回回执。已有记录重试时重新校验原件。

文件发布和数据库事务不是单个原子操作。目录同步后数据库提交仍有可能失败，留下未关联的文件。因此不能把同名文件当作上传回执，成功回执也不等于独立备份。对应的客户端行为见[原始数据上传](../api/raw-data.md#原始数据上传)。

## 停机与恢复

正常停止时，Core 先停止 HTTP、释放写者，再请求 PostgreSQL 快速关闭。集群异常退出时由 Core 报错退出，交给 Tenon 监管，不在进程内另起第二个集群。异常终止后要确认写者已停止，再按[故障排查](../guide/troubleshooting.md)核对挂载和数据。
