# 昵称记忆

![Logo](logo.png)

让 AstrBot 按 **平台与用户 ID** 识别人，并记住昵称和不同群里的名片。默认只记录与机器人发生模型交流的用户，也可以观察普通群消息。

适用：**AstrBot 4.29.4 及以上、5.0 以下**。已针对 4.29.4 核对接口。无额外第三方依赖。

## 工作方式

1. 从消息原始 `sender` 中分开取昵称和群名片；拿不到原始昵称时，只将通用显示名作为低优先级候选。
2. 按 `平台类型 + 用户 ID` 保存档案，同一用户在不同群的名片分别记录。原始昵称或 API 昵称不会被兜底显示名覆盖。
3. 模型请求前，通过 `extra_user_content_parts` 附加本轮说话人及同群成员。
4. 每个附加文本段都调用 `mark_as_temp()`，参与本次请求，但不作为持久化的对话内容保存。

系统提示词和既有历史消息不会被本插件改写。这样的放置方式有利于复用已有前缀，但缓存是否命中仍取决于模型服务、消息布局和实际请求，插件不保证缓存命中率。

这是身份资料记忆：保存昵称、群名片、出现时间和交流次数，不保存聊天正文。平台相同的同一个账号可以跨群被认出；不同平台之间不会自动合并身份。

## 命令

| 命令 | 别名 | 权限 | 作用 |
| --- | --- | --- | --- |
| `/whoami` | `/我是谁` | 所有人 | 查看当前平台中自己的已存档案 |
| `/wholist` | `/昵称名单` | AstrBot 管理员 | 查看当前平台、当前群的成员，最多列 30 人 |
| `/whoforget <用户ID>` | `/删除记忆` | AstrBot 管理员 | 删除当前平台中指定用户的完整档案 |
| `/whostatus` | `/昵称状态` | AstrBot 管理员 | 查看统计、迁移、待保存和写入错误状态 |

指令不建立新的档案，也不增加交流次数。删除是移除已有记录；该用户后续再次交流时会重新建立档案，不是永久拉黑。

管理员身份以 AstrBot 权限设置为准。实际唤醒前缀按实例配置确定。

## 安装与更新

将整个 `astrbot_plugin_user_memory` 文件夹放到 AstrBot 的 `data/plugins/`，在 WebUI 加载或重载。

也可在 WebUI 通过仓库地址安装：

```text
https://github.com/dhc316/astrbot_plugin_username_memory
```

使用 Git 时，进入 AstrBot 的 `data/plugins/` 目录后执行：

```powershell
git clone https://github.com/dhc316/astrbot_plugin_username_memory.git astrbot_plugin_user_memory
```

仓库名为 `astrbot_plugin_username_memory`，插件内部标识保留为 `astrbot_plugin_user_memory`，用于沿用已有配置和 KV 档案。

更新时保留 `metadata.yaml` 的插件名称和作者，覆盖插件代码后重载。不要把旧版代码备份放在插件内部；备份应放在 `data/plugins/` 之外。

### 从 v1 升级

- 首次读取时优先使用 `user_memory.v2`；该键不存在才读取 `user_memory.v1`。
- 将 v1 的昵称、各群名片、群归属、首次和最近时间、交流次数转换为新版结构。
- 新数据写到 `user_memory.v2`，**不删除或修改 v1 键**，便于人工回退核对。
- 如果存在格式损坏或不受支持的存储版本，停止本次记录和写入，并在日志中说明；不会用空档案覆盖旧数据。
- v2 已建立后，不会反复合并旧键，因此删除的档案不会从旧键重新恢复。
- 旧键中的昵称来源无法补推，迁移后先视为已有资料；后续收到真实昵称或 API 结果时更新。

保存使用 AstrBot 提供的插件 KV API。物理数据库位置由宿主决定，不要按固定的 `kv_storage.db` 路径手动清理。

## 配置

保留了旧版所有配置键，原配置可继续使用。更改后重载插件生效。

| 配置 | 默认值 | 说明 |
| --- | --- | --- |
| `enabled` | `true` | 自动记录和注入总开关；管理命令仍可使用 |
| `record_mode` | `llm_only` | `all_group` 时额外观察普通群消息 |
| `max_users` | `2000` | 总用户档案上限，10～100000 |
| `inject_enabled` | `true` | 关闭后继续记录，但不注入 |
| `inject_scope` | `speaker_and_group` | 或设为 `speaker_only` |
| `max_inject_members` | `8` | 其他群成员数上限，0～50 |
| `include_hint` | `true` | 附加“以平台和 ID 识别”的规则 |
| `prefer_nickname` | `true` | 展示时昵称优先，关闭则名片优先 |
| `refresh_via_api` | `false` | OneBot 信息缺失时补充资料 |
| `api_refresh_ttl_hours` | `24` | API 调用最短间隔，1～720 小时 |
| `save_interval_seconds` | `30` | 连续写入最短间隔，5～3600 秒 |
| `whitelist_enabled` | `false` | 限制自动记录与注入的会话 |
| `chat_whitelist` | `[]` | 填入 `/sid` 返回的完整来源；启用但为空则全部不处理 |
| `debug_log` | `false` | 记录不含完整身份资料的诊断信息 |

第一份新状态会立即排队保存。随后发生的变化由定时任务保存，即使之后没有新消息，也会在间隔到期后写入。数据库错误时会保留待保存状态并重试；重载或卸载时立即尝试最后一次保存。数据库持续不可用或进程被强制终止时，尚未成功写入的数据仍可能丢失。

## 平台与数据范围

- OneBot/aiocqhttp：优先从原始消息取昵称和名片，可选 API 补充。
- 其他平台：使用适配器提供的昵称；没有群名片字段时显示“未记录”。平台不提供稳定的账号 ID 时跳过记录。
- 群成员查找始终同时限定平台和群号。各平台相同数字的 ID 或群号不会因此混成一个人或一个群。
- 同一平台类型的多个机器人实例共享账号档案，符合账号 ID 在该平台内的身份范围；如使用自定义适配器，请保证它的账号 ID 在对应平台命名空间内稳定。
- 名字里的换行、引号、标签会以单行字符串形式呈现，防止破坏档案块布局。附加资料不会成为权限授权依据。

## 开发与验证

```powershell
python -B -m unittest discover -s tests -v
```

核心模块不依赖 AstrBot，可用标准库运行测试。集成验证另外使用真实的 4.29.4 `ProviderRequest`、`TextPart`、指令过滤器和插件加载流程，在独立数据目录进行，不接入真实机器人或付费模型。

使用已安装 AstrBot 的 Python 解释器，也可在插件根目录运行：

```powershell
python -B tests/verify_astrbot.py
```

该脚本自行建立临时数据根目录，验证真实 KV、旧档案迁移、请求组装、历史过滤、命令参数及权限，不读取正式机器人配置。

```text
main.py             AstrBot 事件、命令与 API 补充
core/settings.py    配置验证
core/identity.py    身份与名字来源提取
core/store.py       档案、迁移、延迟保存与顺序写入
core/prompt.py      有界、稳定的身份提示
tests/              持久化、隔离、迁移、并发及入口回归测试
docs/logo.md        新 Logo 的设计方向与生成提示
```
