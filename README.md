# Terminal Update Stream

这是一个用于离线录制转换和回放的 Python 3.11 标准库组件。录制端把相邻字符网格转换为确定性的更新命令。回放端执行命令，按帧同步交付不可变的屏幕。

```sh
python3 -B -m terminal_update_stream encode recording.tur -o recording.tus
python3 -B -m terminal_update_stream decode recording.tus -o restored.tur
python3 -B -m terminal_update_stream verify recording.tus
python3 -B -m terminal_update_stream reverse recording.tus -o reversed.tus
python3 -B -m unittest discover -s tests
python3 -B tools/verify_baseline.py --report-dir /tmp/tus-report
python3 -B tools/verify_reverse.py --report-dir /tmp/tus-reverse-report
```

输入可用 `-` 表示 stdin，EOF 才表示输入结束。stdin 连续 30 秒无数据且未收到 EOF 时，以 `input_idle` 终止。成功时 stdout 为 JSON，字段 `frames`、`final_screen_sha256`、`raw_sha256` 分别表示帧数、最终屏幕身份与规范原始录像的 SHA-256。失败退出码为 1，stderr 给出 JSON `error` 和适用的绝对字节 `offset`。命令行参数错误由 argparse 返回。`reverse` 额外在回执中给出源读取核算字段 `source_read_bytes`、`source_logical_bytes`、`source_read_requests`、`source_max_read_bytes`；其别名 `rewind`、`invert` 等价。

## v1 字节格式

多字节整数为小端，有符号整数用二补码。尺寸 `rows,cols` 均为 `u16`，各 1–128，乘积至多 4096，行列从零开始。属性是三个字节 `fg,bg,flags`，颜色 0–15，flags 的第 0 位为粗体、第 1 位为反相，其余位为零。默认笔为 `(7,0,0)`，默认空白为 U+0020 配默认笔。初态每格默认空白，光标 `(0,0)`，笔为默认笔。每格只接受 U+0020–U+007E 和 U+00C0–U+00FF，严格 UTF-8，每个标量占一列。

- `TUR1`（ASCII 四字节）后接尺寸与零或多份快照。快照体依次为 `u16 row, u16 col`、三字节当前笔、行主序的 `rows×cols` 个单元。单元含 `u8 n`、`n` 个 UTF-8 字节（`n` 为 1 或 2，恰好一个允许的字符）、三字节属性。EOF 只能出现在完整头或快照之后。屏幕身份是规范 TUR1 头和该屏幕快照体拼接的 SHA-256。空录像的最终屏幕身份取初态。
- `TUS1`（ASCII 四字节）后接尺寸、零或多帧以及必需的流尾。帧为 `0x46, u32 seq, bytes[32] previous, u32 length, bytes[length] commands, u32 crc`。`seq` 从零连续递增，`previous` 为前屏幕身份，CRC32 从帧标签覆盖至命令区末字节。空命令区合法。
- 流尾为 `0x45, u32 count, bytes[32] final, bytes[32] digest`。`count` 为实际帧数，`final` 为最终屏幕身份，`digest` 为从 `TUS1` 至 `final` 末字节的 SHA-256。所有摘要在线路上用原始字节，流尾之后必须立即 EOF。

| 操作码 | 参数 | 行为 |
| --- | --- | --- |
| `01` MOVE | `u16 row, col` | 在有效坐标处定位光标。 |
| `02` PEN | `u8 fg, bg, flags` | 更新当前笔。 |
| `03` RUN | `u16 n, byte_len`，随后 UTF-8 | 从光标起用当前笔写 `n` 个字符，`1≤n≤cols−col`，字节数在 `n..2n` 且恰好消耗。列移至 `min(col+n,cols−1)`。 |
| `04` CLEAR | `u16 top, left, height, width` | 有效非空矩形填默认空白。 |
| `05` SCROLL | `u16 top, height`，`i16 delta` | 滚动完整列的连续行区，`0<abs(delta)<height`。目标行 `r` 取操作开始时的 `r−delta`，区外来源用默认空白。 |
| `06` EXT | `u16 len`，随后 `len` 字节 | 无状态注释。每项含 `u8 tag,u16 len,value`，标签 1 为不透明值，标签 2 为非空嵌套项序列，其他标签非法。外层深度为 1，最大深度为 4，每层必须恰好消耗。 |

CLEAR、SCROLL、EXT 保持光标和笔。除上述命令外的操作码非法。编码依次尝试不滚动、全屏上滚一行、全屏下滚一行。单行屏幕仅尝试不滚动。候选按行从左向右比较，差异处的连续目标默认空白用最大行内 CLEAR，连续不同且属性相同的非默认空白用 RUN，需要时先 MOVE 和 PEN。最后按 MOVE、PEN 的顺序补齐目标状态。选字节数最小者，平局按候选顺序。编码器不生成 EXT。

每流至多 512 帧，输入和输出各 64 MiB。每帧至多 128 KiB 命令字节、16384 条命令、65536 格写入、64 个 TLV 项、1024 个外层扩展载荷字节。整流命令和写入分别至多 `2^23`。RUN 按字符数、CLEAR 按矩形面积、SCROLL 按整行区面积逐次计费。解析先验外层字段及边界，帧收齐后先验 CRC，再验前屏身份，最后按线序验命令。流截断报实际 EOF，非法字段报字段首字节，多余流尾字节报首个额外字节。

## 嵌入与持久化

```python
from terminal_update_stream import Decoder, Encoder

screens = []
reader = Decoder(screens.append)
with open('recording.tus', 'rb') as source:
    while block := source.read(16384):
        reader.feed(block)
summary = reader.finish()
reader.reset(screens.append)

with open('recording.tur', 'rb') as source, open('example.tus', 'wb') as dest:
    writer = Encoder(dest.write)
    while block := source.read(16384):
        writer.feed(block)
    writer.finish()
```

`Encoder` 同步交付最大 16 KiB 的字节块，`Decoder` 同步交付不可变 `Screen`。自定义接收器必须处理自己的 I/O 或副作用，需要处理短写时可用 `terminal_update_stream.files.write_all`。`feed` 可在任意字节边界切分。校验通过且接收器成功返回后才提交内部帧。上一屏和已交付快照保持不变。尾部校验和真实 EOF 成功后 `finish()` 才确认整流。错误或重入使实例终止，`reset(receiver)` 清除状态并绑定下一条流的接收器。实例可独立交错，单实例由一个调用线程驱动。同步回调与输入源由调用者提供，须按自己的超时和取消策略返回。

编码每帧至多扫描三个候选，每个候选比较整个网格。回放复制一个私有网格，执行开销由命令数、写入格数与载荷长度限定，快照摘要需要遍历网格。会话只持有固定数量网格、当前有界帧和解析状态，I/O 块最多 16 KiB。接收方保存的历史屏幕由调用者管理。单目标输出暂存上限为 64 MiB。

CLI 在调用者控制的本地目录对同目标合作进程使用非阻塞排他锁。拒绝符号链接、非普通目标和输入的同一文件。输入在转换期间须稳定。暂存通过同目录路径原子替换，私有目录内的所有权标记用于持锁识别残留。编码暂存经正式回放核验，解码暂存逐块读回核验帧数、身份、摘要和长度。暂存 fsync 后才替换并 fsync 父目录。替换前故障保持旧内容或缺席状态，可从稳定输入重跑。若替换后目录同步失败，报 `publication_uncertain`，现有目标可能已经可见。用 `verify` 检查 TUS1，或将 TUR1 重新编码后核对帧数和原始摘要。掉电后的持久性依赖本地文件系统正确实现硬链接、原子替换、文件同步及目录同步。

## 倒序发布（reverse）

复盘端从告警结束画面往前排查，需要一份播放器按文件顺序即可从头播放的倒序录像。`reverse` 子命令接收一份在转换期间保持稳定、可寻址的 TUS1 普通文件和目标路径：

```sh
python3 -B -m terminal_update_stream reverse recording.tus -o reversed.tus
python3 -B -m terminal_update_stream verify reversed.tus
python3 -B -m terminal_update_stream decode reversed.tus -o reversed.tur
```

语义与保证：

- 源录像先经与 `verify` 完全相同的 `Decoder`/`pump` 路径核验到真实 EOF；格式错误类别与从源文件开头起算的零基字节偏移和 `verify` 逐字一致（例如仓库单帧黄金录像翻转最后一个字节最低位报 `tail_digest`、偏移 101；CRC 正确但命令越界的帧报与 `verify` 相同的类别和偏移）。
- 源解码交付的快照为 `S_1..S_N`（每帧一份，不含协议初态），发布流按 `S_N..S_1` 各占一帧交付；字符、单元属性、光标 `(row,col)` 与当前画笔 `(fg,bg,flags)` 逐帧一致。重复画面仍各占一帧；零帧空录像保留源的 `rows,cols` 且输出仍为零帧 TUS1（解码得 8 字节 TUR1 头）。源可含任意合法 v1 命令组合（区域滚动、清除、空命令区、合法嵌套注释等）；注释是无状态项，倒序产物由确定性编码器按倒序快照重新规划命令，仍是标准 TUS1 并满足全部 v1 限额。
- 发布前回读暂存文件并用 `Decoder` 逐帧比对解码画面与应交付序列（同时核对帧数、摘要、长度）；即使暂存文件本身是合法 TUS1，只要画面序列不一致就以 `readback` 拒绝发布，不执行替换。
- 把倒序产物再次作为源执行 `reverse` 到另一目标，解码结果逐字节恢复源录像的规范 TUR1（`TUR1` 头加 `S_1..S_N` 快照体）。
- 发布机制完全沿用既有命令：同目标非阻塞排他锁与 `target_busy`、同文件/符号链接/非普通目标拒绝（`target_is_input`/`target_type`）、同目录暂存与硬链接所有权标记、`TUS_TEST_BARRIER` 替换前屏障、fsync 后原子替换并 fsync 父目录。验收失败、写入失败或替换前进程被 SIGKILL 时，已有目标逐字节保留，原先缺席的目标继续缺席；残留暂存在下次运行时按所有权回收，纠正输入后可向同一目标重跑，播放器重新打开完整新录像。
- 资源边界：转换只对源做一次顺序读取，每次读取请求至多 16 KiB，实际取到的源字节数等于源逻辑长度（回执 `source_read_bytes`，上限为逻辑长度三倍，预读/重复读取均计入该包装计数；待发布文件回读使用独立文件对象，单独核算）。除既有那一份待发布数据 inode（私有 `pending` 标记与同目录 `.tus-stage-<key>` 硬链接两个名字、外加零字节持久 `lock`）外，不创建任何存放源字节、快照或中间录像的临时数据文件，也不使用解除链接后仍打开的数据文件。进程内只随帧保留有界的逐帧规范快照体（每帧尺寸受 v1 几何上限约束，帧数至多 512），不积存整份源字节或整套展开网格。

## 测试与基线

离线测试含固定黄金字节、独立矩阵解释器、损坏流及实际管道。故障测试启动真实 encode 和 decode 子进程，等待已同步暂存的有界发布屏障，验证同目标争用，向确切 PID 发 SIGKILL，再独立核验重跑结果。`tests/test_reverse.py` 为倒序命令增加同类覆盖：黄金单帧、含滚动/清除/空命令区/嵌套注释/重复帧的多帧流、空录像尺寸、CLI 与 `verify` 的错误类别和偏移对等、回读序列不符拒绝发布、写入失败保留目标、真实子进程屏障下 SIGKILL/争用/重跑，以及读取计量边界。

`tools/verify_reverse.py` 是倒序功能的端到端离线回归（约 45 秒、80 项检查）：从基线提交 `a66f2ef` 用 `git archive` 提取冻结版包，先用冻结版 `encode` 制作两份计量源——`sparse` 种子 870391、`scroll` 种子 870392，保持 24 行 80 列与 `verify_baseline.generate` 的原有画面规则、仅把帧数延长到 192；随后在离线 2 CPU / 2048 MiB / 128 PID 的 cgroup 环境中，每种录像预热一次，再以全新进程和全新工作目录各运行三次 `reverse` 工作进程，记录从转换开始到发布返回的源读取字节数并取三次最大值（参考运行两份负载均为恰好等于源逻辑长度：sparse 21872 字节、scroll 27161 字节，比值 1.0，最大读取请求 16384）。每一轮都用冻结版 `verify`/`decode` 读取倒序产物，与独立解析构造的倒序 TUR1 逐字节比对，并执行二次倒序恢复源规范 TUR1；脚本还覆盖两类指定拒收、失败保留与重跑、文件卫生以及完整 `unittest discover -s tests`。报告写入 `--report-dir/report.json`（附 `report.sha256`），全部检查通过时退出码为 0。

基线编译与测试在临时副本运行，每轮两个独立工作 PID，各处理稀疏、滚动和密集三组录像。预热一次、实测三次，计时从公共放行到最后一次解码发布完成。报告记录固定输入及切分计划、完整测试 stdout/stderr，以及独立逐帧验证。吞吐为实测轮次中位数，RSS 为 `wait4` 回收的六个实测 PID 的最大单进程峰值，Linux 以 KiB 读取，Darwin 以字节读取后换算。报告带执行环境记录，环境间的吞吐和 RSS 应分别解读。

```sh
python3 -B tools/verify_reverse.py --report-dir /tmp/tus-reverse-report
python3 -B tools/verify_baseline.py --report-dir /tmp/tus-report
```
