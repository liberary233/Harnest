# Harnest 首次公开发布

## 准备 GitHub 仓库

1. 新建一个空的私有 GitHub 仓库。从已审查的独立 Git 快照添加远程地址并推送 `main`。推送前核对目标地址与候选仓库的提交记录。
2. 核对 README、示例配置、第三方许可、贡献指南和安全说明。用首次提交与 wheel、sdist 的文件清单确认私有运行数据、会话和凭据留在本地。
3. 让 GitHub Actions 跑完 macOS 与 Linux 检查。修正失败后再确认候选版本。

初始化步骤参见 [GitHub 本地仓库上传说明](https://docs.github.com/en/migrations/importing-source-code/using-the-command-line-to-import-source-code/adding-locally-hosted-code-to-github)。

## 公开前检查

- 确认项目许可证和版权署名，将 `LICENSE` 随源码与发行包分发。核对品牌图、角色插画及其截图的来源与许可范围。
- 使用空数据目录和标准 CLI 配置，实际跑完一次双 Agent 接力。另测一个 ACP CLI 及 Git 开发房间的 Diff，记录验证通过的版本。
- 复核本地 HTTP 和 WebSocket 的 Host、Origin 和数据访问边界。在标准安装中确认新用户默认只读。
- 公开仓库后启用 GitHub 私下安全报告，并检查 Security 页是否出现报告入口。

## 创建首个 Release

1. 确定首发版本，并对齐 `pyproject.toml`、版本标签和发布说明。当前包版本为 `0.1.0`，可用 `v0.1.0` 作为首个公开版本标签。
2. 从标签对应的干净检出运行 `python -m build`。用全新环境安装 wheel，检查 `harnest doctor`、本机启动、页面资源及房间列表。
3. 创建 GitHub Release 草稿并附上 wheel 和 sdist。发布说明列出安装方式、Git 与 Python 要求、已验证的 CLI 和已知限制。首发后把 GitHub Release 链接补到 README。

参见 [GitHub Releases 文档](https://docs.github.com/en/repositories/releasing-projects-on-github/about-releases)。
