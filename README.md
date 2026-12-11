# Terminal Update Stream

这是一个用于离线录制转换和回放的 Python 3.11 标准库组件。录制端把相邻字符网格转换为确定性的更新命令。回放端执行命令，按帧同步交付不可变的屏幕。

```sh
python3 -B -m terminal_update_stream encode recording.tur -o recording.tus
python3 -B -m terminal_update_stream decode recording.tus -o restored.tur
python3 -B -m terminal_update_stream verify recording.tus
python3 -B -m terminal_update_stream seal recording.tus -o recording.tua
python3 -B -m terminal_update_stream replay recording.tua --frame 120 -o tail.tur
python3 -B -m unittest discover -s tests
python3 -B tools/verify_baseline.py --report-dir /tmp/tus-report
```

`encode`、`decode` 与 `verify` 保持既有行为。`seal` 把一份完整 TUS1 校验到真实 EOF，发布单个自包含归档；源格式错误沿用 `verify` 的类别和从源流起点计的零基字节偏移。`replay` 只凭归档，按零基帧号定位，并用 `-o` 输出从该帧到末帧的规范 TUR1（缺省写到 stdout）。定位失败退出码为 1 且不交付画面。

输入可用 `-` 表示 stdin，EOF 才表示输入结束。stdin 连续 30 秒无数据且未收到 EOF 时，以 `input_idle` 终止。成功时 stdout 为 JSON，字段 `frames`、`final_screen_sha256`、`raw_sha256` 分别表示帧数、最终屏幕身份与规范原始录像的 SHA-256。`seal` 额外报告 `rows`、`cols` 与 `archive_bytes`，`replay` 报告 `frames`、`start`、`end`、`rows`、`cols`。失败退出码为 1，stderr 给出 JSON `error` 和适用的绝对字节 `offset`。命令行参数错误由 argparse 返回。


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

## 封存归档与定位回放

`terminal_update_stream.files.seal(source, target)` 与 `ArchivedRecording(path)` 是同一能力的库接口。归档供另一个进程在只读且无源录像的情况下按帧定位：

```python
from terminal_update_stream import ArchivedRecording
from terminal_update_stream.files import seal

with open('recording.tus', 'rb', buffering=0) as source:
    seal(source, 'recording.tua')
with ArchivedRecording('recording.tua') as recording:
    screen = recording.locate(120)          # 零基帧号
    while screen is not None:               # 逐帧向后，末帧之后返回 None
        screen = recording.step()
```

归档逐字节小端：

- 头 `4s magic 'TUA1', u16 rows, u16 cols, u8 version, u16 count, bytes[32] body, u32 crc`。`body` 是头之后全部字节的 SHA-256，`crc` 覆盖头内其余字段。尺寸须满足 v1 边界，帧数 0–512。
- 记录串，每条 `u8 tag, u16 frame, u16 rows, u16 cols, u32 raw_size, u32 stored_size, bytes[stored_size] stored, u32 crc`。`stored` 为 zlib 压缩载荷，`crc` 覆盖 `stored`。`tag='B'` 存放规范整屏体（第 0 帧及每第 8 帧的检查点）；`tag='D'` 原样存放该校验通过帧的命令字节，回放时施加到同组前一记录所得屏幕。命令字节只依赖本帧与组内前一屏，因此单条记录损坏最多影响其所在组。
- 索引页，每 8 帧一页，定长 165 字节：`u32 crc, u16 first, u8 count, u16 rows, u16 cols, u8 spacing, u8 version` 后接 8 个 19 字节条目 `u16 frame, u8 tag, u32 raw_size, u32 stored_size, u32 stored_crc, u32 offset`，尾部补零。`crc` 覆盖除自身外的整页。页位于记录串之后，其偏移即归档长度减去页数乘页长。

定位从页取组内记录偏移，读取组检查点并顺次施加至目标帧。每次对归档的 `read` 至多 16 KiB，会话只保留当前屏和正在解码的一条记录。整份归档至多 64 MiB、512 帧。

局部损坏：记录与索引页各带 CRC32；任一记录损坏只会让其所在八帧组在定位或步进时明确报错（`archive_record` 或 `archive_index`），其余组照常播放。已在播放的会话在交付受影响帧之前报错停下，之后可在同一会话重新 `locate` 后面的完好帧。全局结构损坏（头 CRC、尺寸、帧数、页结构矛盾、截断、越界长度）在打开时拒绝（`archive_magic`、`archive_header`、`archive_dims`、`archive_frames`、`archive_size`、`archive_index`）。若一条记录的内容在 CRC 下仍违反 v1 的字符、属性、坐标或命令约束，读取该帧报 `archive_frame`。

发布沿用 `encode`/`decode` 的路径：同目标非阻塞排他锁、拒绝符号链接/非普通目标/输入别名、同目录暂存后原子替换并同步目录。封存须把源流读到真实 EOF；发布前从暂存实际读回，核对头、摘要和逐帧恢复结果与源流一致（含末帧之后无多余帧），否则报 `archive_readback`。输入拒收、写入失败或替换前中断时目标保持原样：已存在的逐字节不变，原缺失的仍缺失。纠正输入后对同一目标重跑即可重新发布。

封存与回放各为单线程、单进程工作，单次读取请求不超过 16 KiB，会话只保留当前屏、单条记录与单页索引，不把整套展开画面留在内存，也不另存展开录像。离线回归在 `tests/test_archive.py`：覆盖用种子 870391/870392 的稀疏与滚动负载（24×80、48 帧）核对每份归档不超过 20,000 字节、48 个帧号各自从未打开状态定位的读量不超过 4,096 字节，以及定位结果、连续续播、局部损坏后跨组续播、字节约束下的非法内容拒收和发布恢复；这些检查纳入 `unittest` 与基线脚本。


编码每帧至多扫描三个候选，每个候选比较整个网格。回放复制一个私有网格，执行开销由命令数、写入格数与载荷长度限定，快照摘要需要遍历网格。会话只持有固定数量网格、当前有界帧和解析状态，I/O 块最多 16 KiB。接收方保存的历史屏幕由调用者管理。单目标输出暂存上限为 64 MiB。

CLI 在调用者控制的本地目录对同目标合作进程使用非阻塞排他锁。拒绝符号链接、非普通目标和输入的同一文件。输入在转换期间须稳定。暂存通过同目录路径原子替换，私有目录内的所有权标记用于持锁识别残留。编码暂存经正式回放核验，解码暂存逐块读回核验帧数、身份、摘要和长度。暂存 fsync 后才替换并 fsync 父目录。替换前故障保持旧内容或缺席状态，可从稳定输入重跑。若替换后目录同步失败，报 `publication_uncertain`，现有目标可能已经可见。用 `verify` 检查 TUS1，或将 TUR1 重新编码后核对帧数和原始摘要。掉电后的持久性依赖本地文件系统正确实现硬链接、原子替换、文件同步及目录同步。

## 测试与基线

离线测试含固定黄金字节、独立矩阵解释器、损坏流及实际管道。故障测试启动真实 encode 和 decode 子进程，等待已同步暂存的有界发布屏障，验证同目标争用，向确切 PID 发 SIGKILL，再独立核验重跑结果。基线编译与测试在临时副本运行，每轮两个独立工作 PID，各处理稀疏、滚动和密集三组录像。预热一次、实测三次，计时从公共放行到最后一次解码发布完成。报告记录固定输入及切分计划、完整测试 stdout/stderr，以及独立逐帧验证。吞吐为实测轮次中位数，RSS 为 `wait4` 回收的六个实测 PID 的最大单进程峰值，Linux 以 KiB 读取，Darwin 以字节读取后换算。报告带执行环境记录，环境间的吞吐和 RSS 应分别解读。
