# SVN Work

Windows 上的 SVN 提交工具。它提供独立的资源管理器右键菜单 `SVN Work - Commit (.svnignore)`，并保留 TortoiseSVN 的原生提交入口。

## 使用

在 SVN 工作副本内打开提交窗口，填写提交说明并勾选要提交的变更。双击文件可用 TortoiseSVN 查看差异。双击未跟踪目录可先添加目录，再单独勾选其中的文件。

工作副本根目录的 `.svnignore` 支持 Git 风格的忽略规则，对已跟踪和未跟踪文件都生效。规则文件本身也会从提交列表中隐藏。可在窗口中编辑规则。

```gitignore
/Config/local.json
*.log
!keep.log
```

## 从源码运行

需要 Windows、带 Tkinter 的 Python 3.10 或更高版本，以及 SVN 命令行客户端。差异查看需要 TortoiseSVN。

```powershell
python -m pip install pathspec
python svn_commit.pyw "C:\path\to\working-copy"
```

## 构建与测试

- `svn_commit.pyw` 是提交窗口和 SVN 操作逻辑，可用 PyInstaller 打包为 `SvnCommit.exe`。
- `SvnCommitMenu.cpp` 是资源管理器右键扩展，文件开头给出了 MSVC x64 和 ATL 的构建命令。
- `installer.wxs` 是 WiX Toolset 3 的 x64 MSI 配置，`Payload` 指向存放 `SvnCommit.exe` 和 `SvnCommitMenu.dll` 的目录。

确保 `svn` 和 `svnadmin` 在 PATH 中，再运行回归测试。测试会使用本地临时 SVN 仓库。

```powershell
python tests/regression.py
```
