# CalorieK 一次性离线数据库转换

仅支持 **Schema 3 → Schema 4**。本工具在匹配的 CalorieK 源码树中独立运行，不属于应用启动、安装或恢复流程，也不包含在 GUI 可执行文件中。使用 Windows x64 和本地 NTFS，推荐从匹配的源码/Handoff 根目录用 64 位 Python 3.14 运行；转换器只依赖 Python 标准库和该源码树。

## 选择输入

- 首选由原 CalorieK 在备份功能中生成的原版 Schema 3 ZIP（数据库、`manifest.json`、`config.json`）。不要解压后只拿出 WAL 模式的主文件。备份中旧电脑的路径不会被采用。
- 只有能确认采集来源的、关闭所有写入方后取得的独立回滚模式 Schema 3 SQLite 文件可使用 `--verified-standalone`。该参数是对采集过程的明确确认，不会绕过版本、头部、完整性、文件对象或侧文件检查。有 SQLite `-wal/-shm/-journal`、仅有裸 WAL 主文件、来源不明、损坏、文件被占用，或不是 Schema 3 时拒绝。不要手动删侧文件来通过检查。
- 原件只读。选择源码树之外、本地私有的已存在父目录。报告目录和新库目录均必须不存在，二者不要指向应用当前数据目录。单个输入和解包的数据库大小上限为 8 GiB。

## 预检查

以下是审核通过后在本机使用的模板。先用合成夹具验证；未获真实转换授权，不要代入真实数据路径。

```powershell
$inputBackup = 'C:\Private\isolated-schema3-backup.zip'
$reportDir = 'C:\Private\cal102-review-new'
python -B -m tools.cal102_convert inspect --source $inputBackup --report-dir $reportDir
if ($LASTEXITCODE -ne 0) { throw 'CAL-102 inspect refused' }
$report = Get-Content -LiteralPath (Join-Path $reportDir 'cal102_private_report.json') -Raw -Encoding UTF8 | ConvertFrom-Json
$report.issues | Format-Table table, id, field, code, proposed, review
```

`READY` 表示没有需确认的处置；`REVIEW_REQUIRED` 不代表转换成功，也不发布任何数据库。报告只有行定位、规则与建议处置，没有食品名、备注或营养原值。报告及令牌仍属私有，不上传、不放入 Handoff。确认前逐项复核：冲突的现代值可能被保留；无法证明的旧值、无法表达的质量营养及 CAL-12 同形记录默认保持未知；格式矛盾的完整性降为 0。不能接受某项建议时停止，不存在“强制转换”参数。工具不会推断已经误修复的行，也不提供逐行改值的批处理接口。

## 发布独立的新库

无须复核时，用：

```powershell
python -B -m tools.cal102_convert convert --source $inputBackup --out-dir 'C:\Private\cal102-v4-new'
if ($LASTEXITCODE -ne 0) { throw 'CAL-102 convert refused' }
```

如确实审核并接受本次报告的全部建议，执行同一个 `convert` 命令并附 `--accept-review '<审核确认的 review_token>'`。输入字节、规则或报告所列处置变化都会使旧令牌失效。裸库输入还须在 `inspect`、`convert` 两次显式附 `--verified-standalone`。

只有验证通过、只读重开成功且无覆盖发布后，目标目录才包含 `caloriek.sqlite3` 与 `cal102_private_receipt.json`。收据记录源与目标 SHA-256、映射规则和复核状态，是转换发布时的证据，不是应用启动许可或以后运行中的固定哈希要求。离线产物为独立的 `DELETE` 模式单文件，应用接管并验证有效 Schema 4 后启用 WAL；这可能改变文件头和 SHA-256，不代表历史事实改变，也不会重写收据。转换器不自动修改数据目录或写回源。若在显示结果前中断，只接收完整且经验证的已发布目录；不要把 `.cal102-work-*` 里的临时文件当成成品。拒绝时保留原件和已有目标；如系统锁或异常中断留有私有暂存，请只由用户核对其归属后处理。

应用只打开 Schema 4、只恢复有效 Schema 4 ZIP，不在启动或恢复时修复旧营养。人工验证转换副本后，用应用对应的 `--data-dir` 入口检查新目录，另做 Schema 4 备份。保留旧程序、原库和旧 ZIP；不要让旧程序打开 v4，也不要为回退覆盖已增加的新记录。没有自动反向迁移或合并。

实现参考：[SQLite 文件头](https://sqlite.org/fileformat2.html)、[SQLite URI](https://sqlite.org/uri.html#recognized_query_parameters)、[Windows 文件共享语义](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-createfilew) 和 [Python Windows rename 行为](https://docs.python.org/3/library/os.html#os.rename)。
