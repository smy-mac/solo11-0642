# Terminal Update Stream

这是一个用于离线录制转换和回放的 Python 3.11 标准库组件。录制端把相邻字符网格转换为确定性的更新命令。回放端执行命令，按帧同步交付不可变的屏幕。

```sh
python3 -B -m terminal_update_stream encode recording.tur -o recording.tus
python3 -B -m terminal_update_stream decode recording.tus -o restored.tur
python3 -B -m terminal_update_stream verify recording.tus
python3 -B -m unittest discover -s tests
python3 -B tools/verify_baseline.py --report-dir /tmp/tus-report
```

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

## 多槽位交错中继

`Sender` 与 `Receiver` 让两个槽位的 TUS1 录像交错通过同一条本地顺序字节流。调用方按槽位分别提供录像片段，来源真正结束时调用 `end`；同一槽位一次只接受一份录像，结束后可立即交接下一份。接收端仅凭传输字节区分槽位及其先后交接的多份录像。

```python
from terminal_update_stream import Receiver, Sender
from terminal_update_stream.protocol import StreamError

out = bytearray()

def write(data):          # 可只收部分字节；返回 0 表示暂不推进
    take = min(len(data), 17)
    out.extend(data[:take])
    return take

sender = Sender(write, slots=(0, 1))
sender.begin(0)            # 打开槽位 0 的下一份录像
while chunk := source.read(4096):
    accepted = sender.feed(0, chunk)   # 只接纳前 accepted 字节，其余重送
    if accepted < len(chunk):
        pending = chunk[accepted:]
        while sender.step(16384) == 0:      # 停写：明确暂不可推进
            pass                            # 调用方按自己的策略等待后重试
        sender.feed(0, pending)
sender.end(0)
sender.close()             # 所有槽位空闲后才排队流尾
while not sender.finished:
    sender.step(16384)

results = []
decoder = Receiver(lambda slot, result: results.append(result),
                   {0: screens0.append, 1: screens1.append})
for block in read_blocks():
    decoder.feed(block)
decoder.finish()
```

### 线路格式

`b'MUX1'`、`u8 slot_count`、按升序的 `u8 slot_id * slot_count` 组成流头，槽位在开始时全部声明。之后是零或多段，每段是一份录像的一个块：

```
b'\x01' u8 slot u8 flags u16 rows u16 cols u32 length
bytes[length]
u32 crc32(段内此前全部字节)
```

`flags` 第 0 位表示“本块结束本份录像”，其余位必须为零。同一份录像的块连续属于其槽位，不同槽位的块可任意交错。块载荷是录制 TUS1 流的逐字节切片，因此合法注释与非规范命令表示原样保留。源字节为零的空录像是一份 `length=0` 且结束位置位的块，`rows`/`cols` 给出空白初态；非结束位置的零长度块非法。流尾是 `b'Z'` 加 32 字节摘要，之后必须立即 EOF；摘要为流头与 `b'Z'` 前所有完整段的 SHA-256。块仅在载荷 CRC 通过后才可用，因此流尾摘要只作端到端完整性校验，不参与交付判定。

### 发送端接口

- `Sender(write, slots)`：`write(data)` 每次至多收到 16 KiB，返回接纳的前导字节数（`0..len(data)`，0 表示暂停推进）。`slots` 是 1–255 个不重复槽位号。
- `begin(slot, rows=None, cols=None)`：显式打开下一份录像；零字节空录像的尺寸由此给出。`feed` 也会隐式打开。
- `feed(slot, data) -> int`：接纳前 `n` 字节并把 `n` 计数入 `accepted(slot)`，其余须在可推进后重送。输出暂停时返回 0 且不积存输入。
- `end(slot)`：来源真正结束，排队结束块并关闭本份录像；随后可 `begin`/`feed` 下一份，从 v1 空白初态与独立 v1 预算重启。
- `step(limit=16384) -> int`：向 `write` 交付一段不跨槽的连续块；返回本次被接纳字节数，`0` 即明确暂不可推进。块一旦开始写出必须写完才切换槽位。
- `wanted(slot)` 当前可接纳字节数；`staged(slot)` 已接纳未入块的字节；`accepted(slot)` 累计接纳字节；`done(slot)` 本槽已无未写数据；`close()` 在所有槽位空闲时排队流尾，否则报 `source_open`。

每槽只保存一个至多 16369 字节的暂存区与至多 `MAX_QUEUED` 字节的待写块，`feed` 在待写量达上限或输出暂停时拒绝更多输入，因此不随录像长度增长，也不缓存整份录像。

### 接收端接口

- `Receiver(on_result=None, receivers=None)`：`receivers[slot]` 收到该槽位逐帧的不可变 `Screen`（顺序与单独回放该 TUS1 完全一致）；`on_result(slot, result)` 在本份录像结束的瞬间调用，不等待另一槽位或公共流 EOF。
- `feed(data) -> int`：任意切分地单向消费；`finish()` 要求流尾与真实 EOF。

`result` 在成功时含 `status='ok'`、`frames`、`final_screen_sha256`、`raw_sha256`（空录像为 0 帧与 `rows×cols` 空白初态身份）。录像违例时 `status='error'`，`error` 为 v1 类别，`offset` 为从该份录像自身流头起算的零基字节偏移。块层错误类别：`relay_magic`、`relay_header`、`relay_tag`、`relay_length`、`relay_slot`、`relay_crc`（属录像错误，不终止公共流）、`relay_truncated`、`relay_trailing`、`relay_digest`、`relay_incomplete`。公共流非法交接边界、截断或损坏的归属信息整条拒收，不会把一份录像的数据误交给另一份；公共流结束时尚未确认结束的录像报 `relay_incomplete`，不报成功，此前已确认的录像结果仍可用。

每槽只保存一个至多 16369 字节的块载荷和一个 v1 解析状态；坏录像的块载荷不交付，合法帧已交付则保持不变，坏录像绝不报成功，同槽位下一份录像从空白初态与独立 v1 预算重启。两端均为单遍处理，单次 I/O 至多 16 KiB，不使用磁盘暂存。

编码每帧至多扫描三个候选，每个候选比较整个网格。回放复制一个私有网格，执行开销由命令数、写入格数与载荷长度限定，快照摘要需要遍历网格。会话只持有固定数量网格、当前有界帧和解析状态，I/O 块最多 16 KiB。接收方保存的历史屏幕由调用者管理。单目标输出暂存上限为 64 MiB。

CLI 在调用者控制的本地目录对同目标合作进程使用非阻塞排他锁。拒绝符号链接、非普通目标和输入的同一文件。输入在转换期间须稳定。暂存通过同目录路径原子替换，私有目录内的所有权标记用于持锁识别残留。编码暂存经正式回放核验，解码暂存逐块读回核验帧数、身份、摘要和长度。暂存 fsync 后才替换并 fsync 父目录。替换前故障保持旧内容或缺席状态，可从稳定输入重跑。若替换后目录同步失败，报 `publication_uncertain`，现有目标可能已经可见。用 `verify` 检查 TUS1，或将 TUR1 重新编码后核对帧数和原始摘要。掉电后的持久性依赖本地文件系统正确实现硬链接、原子替换、文件同步及目录同步。

## 测试与基线

离线测试含固定黄金字节、独立矩阵解释器、损坏流及实际管道。故障测试启动真实 encode 和 decode 子进程，等待已同步暂存的有界发布屏障，验证同目标争用，向确切 PID 发 SIGKILL，再独立核验重跑结果。多槽位回归用仓库基线的 `dense`、`scroll`、`sparse` 规则（种子 870391、870392、870393，24×80、各 48 帧）生成 TUS1，翻转 `dense` 最后一字节，两个槽位按 257 字节交替供料；`scroll` 结束后暂停 `dense` 直至其 48 帧全部确认，再送完 `dense`（报 `tail_digest`、零基偏移 734211），随后同槽交接 `sparse`。另一轮在两路都有数据时令输出暂时零进度，恢复后每次最多 17 字节。两份源 TUS1 合计 746590 字节，两种运行的实际传输总量均须不超过源总量加 24576 字节。回放逐帧与独立预期核对，并验证先完成的录像在后续拒收后仍可使用。基线编译与测试在临时副本运行，每轮两个独立工作 PID，各处理稀疏、滚动和密集三组录像。预热一次、实测三次，计时从公共放行到最后一次解码发布完成。报告记录固定输入及切分计划、完整测试 stdout/stderr，以及独立逐帧验证。吞吐为实测轮次中位数，RSS 为 `wait4` 回收的六个实测 PID 的最大单进程峰值，Linux 以 KiB 读取，Darwin 以字节读取后换算。报告带执行环境记录，环境间的吞吐和 RSS 应分别解读。
