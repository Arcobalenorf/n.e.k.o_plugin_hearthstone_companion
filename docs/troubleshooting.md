# 故障排查

## 找不到 Power.log

插件会从正在运行的 `Hearthstone.exe` 自动定位安装目录，并从多个会话文件夹中选择最后更新的 `Power.log`。通常无需填写路径。

1. 在面板点击“配置日志”；
2. 有改动时完全退出并重启 Hearthstone；
3. 进入一局游戏；
4. 查看 `source_state` 是否为 `watching`、`lines_seen` 是否增长；
5. 仍失败时把 `Power.log` 文件或包含会话文件夹的 `Logs` 目录填入自定义游戏数据位置，然后点击输入框旁的“保存自定义位置”。

默认可用以下命令定位：

```powershell
Get-ChildItem "$env:LOCALAPPDATA\Blizzard\Hearthstone" -Filter Power.log -Recurse -ErrorAction SilentlyContinue |
  Sort-Object LastWriteTime -Descending |
  Select-Object -First 10 FullName, Length, LastWriteTime
```

不要填写游戏安装目录、可执行文件或 Deck Tracker 数据目录。

## 有日志但没有角色主动说话

若缺少开场、重连或结算回应，先确认 `llm_data_consent=true`。生命周期没有独立开关。配置 `target_lanlan` 时会定向投递；未配置目标时只依赖宿主恰好一个在线会话的 targetless 路由，零个或多个在线会话都不会投递。超过 30 秒的待投递生命周期会丢弃。接入已经开始的对局应说“重新接上”，不会重放开场。

若希望获得中局主动陪伴，再依次检查：

1. `llm_data_consent=true` 且 `llm_do_not_disturb=false`；
2. N.E.K.O 当前角色是否配置了可用模型；
3. 当前是否在旁观模式；
4. 最近是否有用户聊天，普通事件会安静 30 秒；
5. 是否仍在 25 秒普通冷却或 8 秒关键冷却内；
6. 事件优先级是否达到默认阈值 5；
7. 点击“测试解说”检查 SDK 是否接受提交。

插件不会为每个回合或商店变化都发言。即使关闭免打扰，中局回应仍会保持稀疏并只选择有情绪价值的事件；开场/重连/结算回应随局势共享生效，不受免打扰影响。

## 开启免打扰后还能问酒馆问题吗

可以。保持 `llm_data_consent=true`；模型可在首答同一轮调用 `hearthstone_current_turn` 或 `hearthstone_live_state`，也可由统一 Agent 入口读取同一权威快照。`llm_do_not_disturb` 只抑制中局主动事件；开场、重连和结算始终随局势共享生效。

若查询返回 `llm_data_sharing_not_authorized`，说明数据共享未开启。若状态为空，确认已经进入酒馆且日志正在增长。若面板已有商店/战团但角色仍声称没有炉石能力，依次确认目标角色的 `/api/tools` 已注册 `hearthstone_current_turn` 和 `hearthstone_live_state`、模型请求携带对应 schema、tool callback 返回 `is_error=false` 且 `output` 是非空实时事实文本；再检查 Agent 是否能发现 `query_hearthstone_live_state`。插件必须保持 `passive=false`，否则 Agent 会跳过查询入口。工具 callback 没有可信角色、会话或 turn 字段，因此插件不会从 callback 另起一次主动回复。

## 为什么候选英雄不完整或不能给出具体出牌

候选列表只显示 `Power.log` 明确归属于本地玩家、未隐藏且未锁定的英雄。日志尚未建立本地 controller、某个选项未公开或选择阶段已经结束时，列表可能为空；插件不会根据常见候选数或卡池补猜。列表可用时，统一工具可以结合公共英雄规则和本机样本供角色比较，但不会提供没有来源的全局胜率。“哪张更值得考虑”等定性酒馆建议要求工具当次读到招募阶段、正在更新的完整商店和规则证据；个别费用缺失不会关闭定性比较。若询问可负担性、剩余金币或购买顺序，当前金币和商店所有卡牌的实际费用也必须完整，角色不得用默认 3 费补算，也不得在金币为 0 时把未知费用卡牌直接判为买不起。战斗阶段或缓存状态只能解释已观察信息。

普通对战可在用户主动提问时同轮调用实时工具，共享当前轮次或本地玩家当前可见的具体手牌。若角色仍答不出回合或手牌，先确认局势问答授权已开启、状态为实时，再核对 `/api/tools` 中的两个注册项、对应 tool call 和 callback；没有 tool call 时检查 Agent 入口是否可发现，并重新提问触发当前快照查询，不能沿用较早对话。工具不会提供完整合法操作与目标枚举；字段缺失时应如实说明。对手隐藏手牌、奥秘身份和牌序是永久边界，重新配置日志也不会开放。

排查模型链路时分别核对：单条概况是否收到；目标角色是否可见两个工具及其 schema；模型是否发起 tool call；官方 callback 是否返回非空 output 或明确错误；Agent 是否读取同源快照。概况不能证明商店、手牌等详细事实已送达，SDK 提交也不证明最终回复。模型是否选择工具单独观测，不用重复主动补答掩盖未调用问题。

面板“局势查询链路健康”把这些环节分开显示：日志必须为新鲜，`snapshot revision` 应随实际局势变化增长；同轮工具注册应为 `healthy`；`callback_succeeded` 只表示工具 callback 正常返回，Agent 的同名状态只表示 Agent callback 成功，生命周期的 `submitted` 只表示 SDK 本地提交路径已接管请求。它们都不证明模型已经生成、显示或播放最终回答。出现问题时点击“导出脱敏诊断”，优先提交该 JSON 和对应对话截图，不要提交完整 `Power.log`。

需要观察真实模型行为时，可由隔离矩阵启动 `tests/neko_answer_probe.py --enable-real-e2e`。`SKIP` 表示诊断环境不完整；`answer_timeout`、未调用工具或遗漏事实记录模型/宿主表现，但不自动归因于插件。插件链路应分别以真实日志检查点、官方注册表、精确一次 callback、完整被动包和生命周期提交判断。不要为让模型回答通过而增加私有对话关联、额外重试或提示协议，也不要为绕过 `tool_name_conflict` 停用或覆盖用户正在使用的插件。

## 为什么没有全服胜率

插件没有 HSReplay Tier7 或 Firestone 私有遥测的授权 API，不会抓取其网页。随包赛季资料只描述官方玩法规则，本机统计只代表用户自己的有效结算样本。角色应明确说明此限制；若它给出没有来源的全服胜率，请附上对话和插件状态报告问题，但不要上传完整日志。

## 卡牌目录不可用或已陈旧

查看 `card_catalog.degraded_reason`、`dataset.patch`、`checked_at` 和 `stale`。首次安装需要短暂下载公共当前卡池；超时、HTTP 429/5xx 或离线时，插件会保留旧缓存，不会中断日志监听。确认网络允许访问 `https://hsbg.cards`，并检查 `card_catalog_network_enabled=true`。不希望插件直连该服务时可关闭此项；统一工具仍会返回日志实际观测的实时局势，但卡牌规则依据会减少。少量旧式或不规则金卡 CardID 可能出现在 `missing_ids`；这表示没有可靠规则补全，不影响 Power.log 中的实时身材。

## 已下载卡牌目录，但提示版本无法核实

目录的补丁列表包含未来公告，不代表其中的数据已经上线。2026-11-25 UTC 核验时，官方现行版本是 S14 / 37.0.3，37.2 / S15 预告于 12 月 1 日上线；hsbg.cards 已把 37.2 列在公告第一项，但其 current 卡池没有可核实的补丁绑定。因此 `catalog_patch_unverified` 会保留卡名等参考，暂停基于当前卡牌规则的建议，不能仅靠刷新或等待把预告视为已上线。日志实时局势、金币和已观测费用不受影响。

`catalog_patch_verification_expired` 表示资料核验有效期已结束；`catalog_pool_unverified` 表示来源没有确认返回的是 current 卡池。更新插件与已核实资料后再检查，不要通过修改状态码、扩大有效期或清空统计来绕过它。

## 赛季规则或本地赛季统计暂停

随包资料有日期边界，并在长期运行时重新检查。资料过期、尚未生效、来源无效或补丁不匹配时，相关规则不再参与建议；当前赛季也无法确认时，会停止展示当前赛季统计和新增记录，旧战绩仍保留。当前 S14 核验截止为 2026-12-01 UTC（不含当日），不会提前启用预告中的 S15，也不会在截止后继续把新对局记入 S14。安装已完成核验的新资料后恢复，不需要清空已有统计。

## 对手阵容看起来过时

这是正常边界。Power.log 只能在公开观察到对手战团时记录，UI 和工具会显示 `last_seen_round` 并标记非当前。插件不会推测对手之后的购买、出售或强化。

## 独立诊断浮层问题

常见错误包括 `windows_required`、`tkinter_unavailable`、`python_probe_failed`、`overlay_script_missing` 和 `overlay_exited_early`。诊断浮层不是自动陪玩输出，失败不会影响角色回复。

浮层运行但不可见时，确认炉石窗口未最小化，标题包含 `Hearthstone`、`炉石传说`、`爐石戰記` 或 `하스스톤`，然后点击“测试解说”。只有这类显式诊断消息会进入浮层；真实陪玩由当前 N.E.K.O 角色界面与语音输出。

## 本地统计存储处于降级状态

面板出现 `stats:load_store_err`、`stats:load:<异常类型>` 或 `stats:load_invalid` 时，表示启动时未能可靠加载已有统计。核心陪伴仍可工作，但本次运行会禁止统计记录和清空，避免用空基线覆盖未知历史。`stats:writer_unavailable`、`stats:store_err`、其他 `stats:<异常类型>` 或 `stats:clear_compensation_unconfirmed` 则表示最近一次聚合统计写入未能确认；当前内存统计可能尚未持久化，清空补偿无法确认时会先恢复清空前的内存统计。

不要连续重复清空。先记录错误码，停止并重新启动插件，再刷新面板核对场次；若问题持续，提交插件/N.E.K.O 版本和错误码，不要附带完整 `Power.log`。插件只停止自己拥有的统计 writer，SDK Store client 的生命周期由 N.E.K.O 宿主管理。

## 状态或卡牌不准确

游戏更新可能改变日志格式。记录插件/N.E.K.O 版本、模式、阶段、`source_state`、`lines_seen`、`last_event_kind`、`last_error_code` 和是否发生日志轮换，或直接导出面板提供的脱敏诊断。不要直接上传完整 `Power.log`；按[隐私说明](privacy-security.md#问题报告与合规)裁剪并脱敏。

## 恢复 log.config

首次修改已有配置时会创建 `%LOCALAPPDATA%\Blizzard\Hearthstone\log.config.neko.bak`。插件不会覆盖已有备份或卸载时自动恢复。退出 Hearthstone 后比较当前文件与备份，确认没有其他工具新增配置，再手动处理。
