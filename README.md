# SVN Work

Windows 上的 SVN 提交工具。通过资源管理器右键菜单 `SVN-Commit...` 打开提交窗口，使用项目的 `.svnignore` 筛选变更。

## 使用

安装带命令行工具的 TortoiseSVN。使用 `.svnignore` 规则还需安装 Git for Windows。

在工作副本中右键单个已纳入版本控制的文件或目录，或右键已纳入版本控制的目录内的空白处，选择 `SVN-Commit...`。提交列表以所选文件或目录为范围。勾选变更并填写提交说明后，点 **Commit** 查看提交进度和结果。双击文件可用 TortoiseSVN 查看差异。

在提交窗口点 **.svnignore rules…** 编辑规则。规则保存在工作副本根目录下的 `.svn/.svnignore`，对已跟踪和未跟踪文件都生效。如果该文件尚未创建，应用会读取工作副本根目录原有的 `.svnignore`。规则以工作副本根目录为基准，`/2/` 只匹配根目录的 `2`，`2/` 匹配任意层级名为 `2` 的目录。

```gitignore
/Config/local.json
*.log
!keep.log
```

可在 Windows 的“应用和功能”中卸载 SVN Work。卸载时会显示配置目录 `%LOCALAPPDATA%\SVN Work`，并提供删除本地配置的选项。默认保留配置。

## 从源码运行

源码运行另需带 Tkinter 的 Python 3.10 或更高版本。

```powershell
python SvnWork.pyw "C:\path\to\working-copy"
```

## 构建

- `SvnWork.pyw` 是提交窗口和 SVN 操作逻辑，可用 PyInstaller 打包为 `SvnWork.exe`。
- `SvnWorkMenu.cpp` 是资源管理器右键扩展，文件开头给出了 MSVC x64 和 ATL 的构建命令。
- `installer.wxs` 是 WiX Toolset 3 的 x64 MSI 配置，`Payload` 指向存放 `SvnWork.exe` 和 `SvnWorkMenu.dll` 的目录，链接时使用 `-cultures:en-US`。
