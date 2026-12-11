# Terminal Update Stream

这是一个用于离线录制转换和回放的 Python 3.11 标准库组件。录制端把相邻字符网格转换为确定性的更新命令。回放端执行命令，按帧同步交付不可变的屏幕。

```sh
python3 -B -m terminal_update_stream encode recording.tur -o recording.tus
python3 -B -m terminal_update_stream decode recording.tus -o restored.tur
python3 -B -m terminal_update_stream verify recording.tus
python3 -B -m terminal_update_stream export recording.tus 3 19 16 40 -o window.tus
python3 -B -m unittest discover -s tests
python3 -B tools/verify_baseline.py --report-dir /tmp/tus-report
python3 -B tools/verify_export.py --report-dir /tmp/tus-export-report
```

`export` 把一份已通过 v1 校验的 TUS1 裁成只含共享矩形的标准 TUS1。矩形由零基起始行、起始列和正整数高度、宽度给出（上例为 `top=3,left=19,height=16,width=40`），必须完整落在源屏幕内；越界、空矩形或形状错误以 `rectangle` 拒绝（CLI 退出码 1，stderr 为 JSON）。矩形左上角成为输出屏幕原点；每份源快照对应一份输出快照，矩形内字符与 `fg,bg,flags` 原样保留。源光标在矩形内时保留相对坐标与当时画笔；在矩形外时输出光标固定为 `(0,0)`、画笔固定为 `(7,0,0)`。从窗外滚动进入窗口的字符按实际进入的那一帧裁出，自然可见。CLI 同时接受 `export INPUT TOP LEFT HEIGHT WIDTH -o OUT`、`export INPUT TOP,LEFT,HEIGHT,WIDTH -o OUT`、`export INPUT --rect TOP,LEFT,HEIGHT,WIDTH|TOP LEFT HEIGHT WIDTH -o OUT` 与 `--top/--left/--height/--width` 写法；`INPUT` 可为普通文件或 `-`（stdin）。成功回执与 `verify` 同构，`frames`、`final_screen_sha256`、`raw_sha256` 全部对应交付的窗口录像（`raw_sha256` 是窗口 `TUR1` 头加全部裁后快照体的 SHA-256）。

导出会话复用 `Decoder` 解析整份源流：CRC、前屏身份、命令线序、v1 限额与真实 EOF 验收与 `verify` 完全一致，只写窗外的命令和 `EXT` 注释也照常校验；源格式错误给出与 `verify` 相同的错误类别和从源流头算起的零基字节偏移。输出帧由确定性的窗口规划器生成：除逐格补丁外，它按固定顺序尝试全部合法整窗滚动位移（`0<|delta|<height`，同长度取先列候选），因此相隔多帧的滚动日志可用一条 SCROLL 加新行 RUN 紧凑编码；相同裁后快照序列无论源的窗外内容、注释、帧内中间画面或命令表示如何，都产生逐字节相同的 TUS1。空录像输出带矩形尺寸、帧数为 0 的合法空流（流头加流尾共 77 字节量级，随尺寸不变）。导出只保留一个源网格、一个上一窗口屏幕和有界解析/帧缓冲，源只读一遍、每次读取请求不超过 16 KiB，不积存整条录像。

发布沿用编码/解码命令的同一套本地协议：目标父目录内的 0700 私有目录与非阻塞排他锁、拒绝符号链接/非普通目标/输入同文件别名、同目标争用报 `target_busy`、同目录暂存与硬链接标记、产物经独立 `Decoder` 逐块读回核对帧数/身份/摘要/长度、暂存 fsync 后原子 `replace` 并 fsync 父目录；源拒收、写入失败或替换前进程被 SIGKILL 时旧目标逐字节保留、原本缺席仍缺席，替换后目录同步失败报 `publication_uncertain`。可用 Python API：

```python
from terminal_update_stream import Exporter, Rect
from terminal_update_stream.export import export
from terminal_update_stream.files import export_convert

export('recording.tus', 'window.tus', Rect(3, 19, 16, 40))
with open('recording.tus', 'rb') as source:
    receipt = export_convert(source, 'window.tus', '3,19,16,40')
```

`tests/test_export.py` 随现有 `unittest discover -s tests` 执行，覆盖矩形/光标规则、单行单列与重复/空更新、空流、种子 870392 的 24 帧容量验收（独立裁后快照经冻结 `encode` 为 18,526 字节，本命令实际发布 3,887 字节且不超过 4,096）、冻结基线 `verify`/`decode` 互操作与全部 24 帧独立核对、等价源逐字节一致、任意短读切分、CRC 正确但窗外命令非法的帧、末摘要字节翻转、stdin、同文件别名、争用/SIGKILL 保留与重跑、目录同步失败。`tools/verify_export.py` 复现题述离线验收：预热一轮后换新进程与工作目录实测三轮，以已发布文件长度最大值判定，并逐轮用冻结读回与独立预期快照核对。

输入可用 `-` 表示 stdin，EOF 才表示输入结束。stdin 连续 30 秒无数据且未收到 EOF 时，以 `input_idle` 终止。成功时 stdout 为 JSON，字段 `frames`、`final_screen_sha256`、`raw_sha256` 分别表示帧数、最终屏幕身份与规范原始录像的 SHA-256。失败退出码为 1，stderr 给出 JSON `error` 和适用的绝对字节 `offset`。命令行参数错误由 argparse 返回。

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

## 测试与基线

离线测试含固定黄金字节、独立矩阵解释器、损坏流及实际管道。故障测试启动真实 encode 和 decode 子进程，等待已同步暂存的有界发布屏障，验证同目标争用，向确切 PID 发 SIGKILL，再独立核验重跑结果。基线编译与测试在临时副本运行，每轮两个独立工作 PID，各处理稀疏、滚动和密集三组录像。预热一次、实测三次，计时从公共放行到最后一次解码发布完成。报告记录固定输入及切分计划、完整测试 stdout/stderr，以及独立逐帧验证。吞吐为实测轮次中位数，RSS 为 `wait4` 回收的六个实测 PID 的最大单进程峰值，Linux 以 KiB 读取，Darwin 以字节读取后换算。报告带执行环境记录，环境间的吞吐和 RSS 应分别解读。
