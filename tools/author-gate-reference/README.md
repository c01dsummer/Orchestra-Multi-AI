# 作者启动门禁参考判定

[作者启动门禁契约](../../routing/AUTHOR-GATE.md)（策略版本 author-launch/v2）的标准库参考实现，配合虚构向量 [`examples/author-gate/vectors.json`](../../examples/author-gate/vectors.json) 使用。

- **纯计算**：只按调用方给出的快照计算判定、许可记录、拒绝审计记录与交付证据结论；不读写来源、不加锁、不落盘、不调用模型或网络。命令行入口只读取指定的向量文件。
- **不是执行器，也不是强制门禁**：门禁只在使用者自备的私有执行器按契约持锁判定、落盘许可时生效。私有执行器不应导入本目录代码，用同构测试对照向量即可。
- 需要 Python 3.10 或更新版本，仅用标准库。

在仓库根目录运行：

```bash
python3 -B tools/author-gate-reference/author_gate.py examples/author-gate/vectors.json
python3 -B -m unittest discover -s tools/author-gate-reference -v
```

第一条逐条输出「通过」或「不符」及不符的字段名，全部通过时退出码为 0，有不符为 1，文件无法读取或格式无效为 2；不输出向量内容。第二条为离线测试，CI 的「离线测试」任务同样运行。

## 接口

| 函数 | 作用 |
| --- | --- |
| `evaluate(request, snapshot, policy, stage="early")` | 一次启动的判定；`stage` 为 early（早检，例外不比对提示摘要）或 permit（权威许可的判定，不核对运行标识、许可编号、签发时间与规范 JSON） |
| `issue_permit(request, snapshot, policy, permit_id, at, entry)` | 权威许可的纯计算版本：放行时返回许可记录与 `permit_sha256`，拒绝时返回拒绝审计记录；不写任何文件。判定放行后再按序核对许可行本身，排在全部判定码之后：`run_id` 须为可用编号，否则 `AUTHOR-LAUNCH-DENIED`（reason 为 run-id）；`permit_id` 须为可用编号且未被 `snapshot.permits` 中任一行使用（作废记录、损坏行也算），否则 `AUTHOR-PERMIT-WRITE`（reason 为 permit-id）；`at`（按原样写入 `issued_at`，默认 2026-01-02T00:00:00+00:00）须为带时区的时间（见下文），否则 `AUTHOR-PERMIT-WRITE`（reason 为 issued-at）；最后许可行须能写成规范 JSON（见下文），否则 `AUTHOR-PERMIT-WRITE`（reason 为 encoding），例如 `entry`、`auth_resolved` 或 `model` 含孤立代理字符，或 `entry` 含 NaN、无穷大、不是字符串的键：不返回许可与摘要，不占锁、不消费例外，不抛出异常。拒绝审计记录中写不成规范 JSON 的字段（如这样的 `entry` 或 `at`）记 null |
| `permit_evidence(row, rows, records, require=False, outer_run_id=None, families=None)` | 一条运行记录的交付证据结论：verified、invalid、missing 或 legacy，附错误说明。v2 记录的许可须是按当前策略完整签发的许可：字段与契约第八节一致、不缺不多，`policy` 为 author-launch/v2，`risk` 为 normal 或 high，`linked_ids_sha256` 为 64 位小写十六进制，`issued_at` 带时区（启动判定仍把旧许可计作者）；许可内容写不成规范 JSON 的 UTF-8 字节（如含孤立代理字符、NaN 或无穷大、不是字符串的键）时判 invalid（launch permit not encodable），不抛出异常；`run_id` 须为可用编号，两侧缺失不算一致；`outer_run_id` 是调用方已核对的外层运行标识，同样须可用。写着该许可编号的每一行先按启动判定的口径读取：给出 `families`（受管策略的家族列表，列表或元组）时许可行的家族须在其中，否则是损坏行，与启动判定相同；省略时任何可用家族名都按许可行读取，唯一性核对更保守；需要读账本时，`families` 不是有效的家族列表（非空、可用编号、不重复、不含 human）即判 invalid。损坏行在核对唯一之前按任务归属处理：`work_id` 可读且是本记录与许可以外的任务时跳过，属于本任务或读不出任务时判失败；格式有效的同编号许可行不论属于哪个任务都只能有一条。许可之后的完整 void：任务与运行标识都与许可相同时作废许可（判失败）；其他任务的是编号冲突（判失败）；同一任务、运行标识不同的不作废许可，但同样判失败 |
| `run_document(document)` | 逐条核对向量文件，返回每条的编号、是否通过与不符的字段名 |

可用编号：ASCII 字母或数字开头，其后为字母、数字或 `._-`，至多 128 个字符；`work_id`、`permit_id`、`run_id`、例外 id 都用这一语法。

带时区的时间（`at`、`now`、`voided_at`、例外的 `not_before` 与 `expires_at`）只认 [契约](../../routing/AUTHOR-GATE.md) 第二节的一种写法：完整日期（`YYYY-MM-DD`、`YYYYMMDD`、`YYYY-Www-D`、`YYYYWwwD`），`T` 或一个空格，时刻（`hh`、`hh:mm`、`hh:mm:ss`、`hhmm`、`hhmmss`，只有秒可带 `.` 或 `,` 小数），再接 `Z` 或 `±hh`、`±hh:mm`、`±hhmm`，例如 `2026-01-02T00:00:00Z`、`2026-01-02T08:00:00.5+08:00`、`20260102T000000+0000`。签发、交付证据、作废与例外有效期共用模块常量 `INSTANT` 这一个语法；时刻由捕获的数字经 `date`、`date.fromisocalendar`、`timezone` 与 `datetime` 构造，不调用 `datetime.fromisoformat`。后者在 3.10、3.11、3.12 上接受的写法各不相同，3.12 还会把 `+05:99` 读作 `+06:39`、把缺日的周日期读作周一；改用固定语法后，Python 3.10 及更新版本的判定一致，读出的时刻也相同。小数秒精确到微秒：取前六位，不足六位补 0，不舍入，更细的位不影响时刻（`.1234567` 与 `.123456` 是同一时刻），与此前在 Python 3.11 及更新版本上读出的时刻相同。不合这一写法，或日期、时刻、偏移不存在，即为无效时间。原字符串只在判定时解析，记录、摘要与输出都用原样。

规范 JSON（[契约](../../routing/AUTHOR-GATE.md) 第八节「许可摘要」）：签发与交付证据共用同一个编码，许可摘要 `permit_sha256(record)` 是它的 SHA-256。只接受严格 JSON：键都须是字符串（`json` 会把其他键改写成字符串，不接受），数不能是 NaN 或无穷大（`allow_nan=False`）；键排序、无空白、非 ASCII 原样，再按 UTF-8 严格编码（孤立代理字符即失败）。合乎的许可字节与此前相同；不合的 `permit_sha256` 抛出 TypeError 或 ValueError，不给摘要，也不经转义或替换另取摘要。`linked_ids_sha256(ids)` 对编号做同样的严格检查，字节写法（ASCII 转义与默认分隔）不变。`refusal_record(...)` 的每个字段都能写成规范 JSON，调用方给的值写不成时记 null。

入参不会被修改。所有拒绝都带固定诊断码，异常输入一律默拒，不抛出异常（`stage` 取值非法除外，那是调用方错误）。

## 输入

**policy**（受管策略，字段不缺不多，否则 `AUTHOR-POLICY`）

| 字段 | 说明 |
| --- | --- |
| `version` | 固定为 author-launch/v2 |
| `families` | 已知引擎家族；不含 `human` |
| `high_risk_pair` | 两个不同的成对家族 |
| `writer_lock_scope` | all 或 high |
| `model_families` | 解析后模型名到家族的受管表；表外视为无法识别 |
| `harness_families` | 只能连到一家的入口到家族的映射 |
| `default_harness` | 各家族未指定入口时的默认入口 |
| `ack_required` | 正式任务是否要求知情声明 |
| `reviewers` | 与规则表同义的复审配对，供复审门禁使用 |
| `probe` | `task_markers`（标签提示词表）、`instruction_files`（受管指令文件名单）、`input_sha256`（固定探测提示的摘要） |

**snapshot**（调用方读到的来源，省略的字段按空值处理）

| 字段 | 说明 |
| --- | --- |
| `registry` | 受管登记：`high_risk`、`parents`、`authors`、`writer_locks` |
| `log_registry` | 不受信登记，字段同上，只补 `parents` 关系与引擎作者；其中的写方锁与 `human` 作者会被拒绝，`high_risk` 不作风险分级依据；它补的关系与作者照样计入关联集与作者，但不作原写家续写的依据：续写只认受管登记的 `parents` 连到本任务的编号上的受管写方锁，以及那里由受管登记、运行记录与未作废许可记下的作者（契约第五节） |
| `runs` | 运行记录；读取 `work_id`、`engine`、`role`、`actual_engine_families`，其余字段忽略 |
| `permits` | 许可账本中的许可与作废记录；作废记录须带契约第八节的全部字段，否则按损坏行读取；完整的作废记录只作废在它之前、`work_id` 相同且 `run_id` 等于许可可用 `run_id` 的那条许可，没有可用 `run_id` 的旧许可不会被作废 |
| `adhoc` | 临时编号表：`{编号: {"day": 当日标识, "agent": 助手}}`；表外编号视为正式任务 |
| `exceptions` | 受管例外文档，或 null |
| `unavailable` | 读不到或取不到的项：registry、runs、permits、launch_lock、exceptions、permit_write、refusal_audit |

**request**（本次启动；`engine`、`role`、`work_id` 必填，其余可省略，出现未知字段即拒绝）

| 字段 | 说明 |
| --- | --- |
| `engine`、`role`、`work_id` | 家族、角色（code、other、review）、规范任务编号 |
| `risk` | 自报风险，字符串 normal 或 high；写了其他字符串即拒绝（reason 为 risk-invalid），受管登记为高风险时也一样；不是字符串的值（数字、布尔值、列表等，复审也一样）按请求取值非法拒绝（reason 为 request），先于风险判定；非复审启动可省略或写 null（由受管登记定级，未登记高风险为 normal），写空字符串则算写了其他值，同样拒绝；复审省略、写 null 或空字符串都按未写风险拒绝（reason 为 risk-required） |
| `model`、`harness` | 解析后的模型名与入口；早检时模型可为空 |
| `agent`、`today` | 发起助手与受管时区的当日标识，用于临时编号 |
| `ack` | 知情声明 |
| `probe`、`purpose`、`task` | 探测标志、用途、任务标签 |
| `business_input` | 是否携带提示文本、提示文件、非空标准输入、提交或额外授权 |
| `cwd` | 探测目录：null 表示由运行器自建；否则为调用方的核查结果 `absolute`、`real_directory`、`owned_by_caller`、`mode`、`empty`、`names_on_path` |
| `home` | 用户级指令核查结果：`instruction_files_present`、`entry_masks_home` |
| `exception_id`、`input_sha256`、`now` | 例外引用、本次提示字节摘要、带时区的当前时间 |
| `run_id`、`auth_resolved` | 写入许可记录的运行标识与最终凭据档位标签；`run_id` 在 `issue_permit` 中必填（隔离入口为外层运行标识），早检与 `evaluate` 可省略 |

## 输出

`evaluate` 返回 `allowed`、`code`（主码）、`codes`、`reason`、`missing_approval`、`purpose`、`affects_lock`（放行的非复审启动为 true）、`exception_id`、`work_id`、`engine`、`role`、`risk`、`linked_ids`、`authors_before`、`lock_before` 与 `warnings`（关联集外被跳过的坏历史）。

`AUTHOR-LAUNCH-DENIED` 的 `reason` 取值：request、snapshot、risk-required、risk-conflict、risk-invalid、review-ack、review-high-risk-family、review-author、review-no-author、review-pairing、human-author-untrusted、adhoc-identity、adhoc-role、ack、run-id（只由 `issue_permit` 给出），以及形状检查没有预见的异常输入 unexpected（同样默拒）。`AUTHOR-PERMIT-WRITE` 的 `reason` 为 permit-id 时指拟用的许可编号无效或已被占用，为 issued-at 时指签发时间不是带时区的时间（契约第二节的写法），为 encoding 时指许可行写不成规范 JSON 的 UTF-8 字节，写入不可用时为 null。`PROBE-ISOLATION-CWD` 的 `reason` 指出未通过的核查项，`PROBE-PURPOSE-CONFLICT` 的 `reason` 指出矛盾类型。

## 向量格式

```text
format     固定为 author-gate-vectors/1
policy     共用的受管策略
vectors    [{id, covers, note, policy?（浅覆盖共用策略）, snapshot, stage?, permit_id?, request, expect}]
sequences  [{id, covers, note, policy?, snapshot, steps}]
```

`expect` 中出现的键逐一与判定结果比较；`permit` 只比较给出的许可字段，为 null 表示不应签发许可。序列的步骤共用一份快照：带 `request` 的步骤是一次启动，权威许可放行时把许可追加进快照；`{"run": 运行记录}` 追加运行记录；`{"void": {"permit_id", "work_id"}}` 是简写，追加一条字段齐全的作废记录：`run_id` 取快照中编号相同的第一条格式有效许可行（家族为任一可用名即可，不比对受管策略）的 `run_id`（须为可用编号），`reason` 为 never_started，`entry` 为 host，`voided_at` 为 2026-01-02T00:00:00+00:00。没有这样的行，或它没有可用的 `run_id`（旧许可）时，`run_id` 为 null，不编造，这条作废记录即为损坏行。步骤中写明的字段（`run_id`、`reason`、`entry`、`voided_at`）优先，写成不合格式的值照样是损坏行；简写缺 `permit_id` 或 `work_id`、或写了其他字段时，向量文件无效。快照里直接写出的作废记录不经简写补全。要签发许可的权威许可步骤，`request` 须带 `run_id`；`permit_id` 省略时取 `p-〈编号〉`；它不是可用编号时（序列步骤的编号含 `#`，或编号超过 126 个字符），改取 `p-` 加编号 UTF-8 字节的 SHA-256（64 位小写十六进制），同一编号总得到同一个可用编号，报告的编号不变。默认编号同样须未被占用；显式给出的 `permit_id` 原样使用，无效或已被占用时照常拒绝。序列只模拟锁内串行，不代替真实并发或崩溃测试。
