# vendor/reader.py 来源与修改说明

`reader.py` 修改自 fanyuantaier/wechatauto-replica（Apache-2.0），固定提交
`c030e8f2b101143365d76c6a5546d8634e576cb7`（版本 1.2.4.2）。许可证见同目录 `LICENSE`。

## 本地修改

- 将上游包日志导入替换为标准库 `logging`，避免导入整个上游包及其 GUI 模块。
- 调用入口（`collect.py` 的 `ReadOnlyDB` 子类）禁用密钥落盘、读取旧密钥缓存和跨账号自愈；
  只保留 `contact.db` 与 `message_N.db`，并在进程内存中取密钥。
- 按消息所属分片的 `Name2Id` 表映射发送者，保留分片名与 `server_id` 供消息身份判定；
  不跨分片合并数字发送者 ID。
- 未复制发送消息、朋友圈、媒体下载、GUI、写进程内存等模块。

## 限制

这是部分源码复用的适配版本，并非独立从零实现；仍依赖微信数据库格式与
密钥提取路径的版本兼容性（微信客户端升级后可能失效）。
