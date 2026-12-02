# 部署到 Streamlit Community Cloud（公网链接）

目标：拿到一条 `https://<app-name>.streamlit.app` 链接，发给任何人即可使用。
预计耗时 **10 分钟**，其中只有第 2 步需要账号授权。

> 前提：需要 GitHub 账号与 Streamlit 账号（可直接用 GitHub 登录）。
> 如果不想用云托管，跳到文末"备选方案"。

---

## 步骤 1 · 建一个干净的空仓库并推上去

本仓库已经是独立 git 仓库，且**没有任何历史**（因此不存在"旧提交里带密钥/大文件"的问题）。
在 [github.com/new](https://github.com/new) 建一个**空**仓库（不要勾 README/.gitignore），
然后在本目录执行：

```bash
git remote add origin https://github.com/<你的用户名>/<仓库名>.git
git branch -M main
git push -u origin main
```

如果推送时要求凭据，用 GitHub 的 Personal Access Token 作为密码（或走 `gh auth login`）。
**不要**把 `.streamlit/secrets.toml` 推上去 —— 它已被 `.gitignore` 排除。

## 步骤 2 · 在 Streamlit Cloud 新建应用

1. 打开 <https://share.streamlit.io/> → **Create app** → *Deploy a public app from GitHub*；
2. Repository 选刚推的仓库，Branch 选 `main`，**Main file path 填 `app.py`**；
3. 点 **Advanced settings**：
   - **Python version 选 3.11**；
   - **Secrets** 里粘贴下面这段并把值填上（这就是全实例唯一的密钥入口）：

```toml
LLM_BASE_URL = "<对话模型服务地址>"
LLM_API_KEY = "<对话模型密钥>"
LLM_MODEL = "<对话模型名>"

EMBEDDING_BASE_URL = "<嵌入模型服务地址>"
EMBEDDING_API_KEY = "<嵌入模型密钥>"
EMBEDDING_MODEL = "<嵌入模型名>"

AHAU_SESSION_ISOLATION = "1"
AHAU_DEPLOY_ENV = "development"
MAX_UPLOAD_MB = "50"
```

4. 填 **App URL**（自定义子域名）→ **Deploy**。

首轮构建约 3–6 分钟（装依赖 + 启动）。构建日志里有任何 traceback 都会被界面直接显示出来，
不需要另找地方看日志。

## 步骤 3 · 部署后自查（照单勾）

- [ ] 页面能打开，左上角是蓝色渐变品牌标记，标题为 **AAU Research AI / 科研工作台**；
- [ ] 浏览器地址栏出现 `?ws=<一长串十六进制>`（说明会话隔离已生效）；
- [ ] 侧边栏尾部有"数据仅当前会话有效"的说明文字；
- [ ] 与模型对话能正常返回（说明 `LLM_*` 生效）；
- [ ] 知识库页上传一份小 PDF，能入库并检索出引用（说明 `EMBEDDING_*` 生效）；
- [ ] 上传一个 **大于 50 MB** 的文件，被明确拒绝并提示上限（说明上限双处生效）；
- [ ] **换一个隐私窗口**（或换一台设备）打开**不带 `?ws=` 的裸链接**，看不到上一个会话的知识库与对话；
- [ ] 在另一台机器/手机上打开，功能正常（说明没有依赖本机环境的路径或服务）。

## 步骤 4 · 把链接和演示流程发给评委

用 [JUDGE_DEMO_FLOW.md](JUDGE_DEMO_FLOW.md) 里的顺序演示，并提前拍好那里的截图清单。

---

## 需要知道的运维事实

| 事项 | 说明 |
| --- | --- |
| 实例休眠 | 无人访问约十余分钟后自动休眠，**下次访问会自动唤醒**（首次唤醒需等几十秒），链接不会失效 |
| 数据留存 | 按会话隔离、随会话回收；实例重启后所有会话目录清空。演示前**不要**指望昨天上传的资料还在 |
| 上传上限 | 单文件 50 MB（`MAX_UPLOAD_MB` 与 `.streamlit/config.toml` 的 `server.maxUploadSize` 双处口径） |
| 费用 | Community Cloud 免费层即可；模型调用费用发生在**你填的模型服务**侧 |
| 并发 | 少量并发无压力；本设计对每个会话各建一套数据目录，访客多时占用的是磁盘与嵌入额度 |
| 敏感资料 | **不要**让评委上传涉密/未公开数据：公网实例按约定不留存，但资料确实会经模型服务处理 |

## 备选方案 · 本机跑 + 内网穿透（不依赖 GitHub）

```bash
streamlit run app.py --server.port 8501 --server.address 0.0.0.0
# 另开一个终端，把本地端口映射成公网地址（示例用 Cloudflare 隧道）
cloudflared tunnel --url http://localhost:8501
```

注意：这种方式下链接可用的前提是**本机不休眠、隧道不停**，
且 Secrets 要通过 `.streamlit/secrets.toml` 或环境变量提供。
仅作为云托管不可用时的兜底。

## 排障

| 现象 | 原因与处理 |
| --- | --- |
| 界面停在"首次配置向导" | Secrets 没填或键名拼错；`LLM_*` / `EMBEDDING_*` 六项都要有值 |
| 启动即报存储/部署形态错误 | Secrets 里漏了 `AHAU_DEPLOY_ENV` 或 `AHAU_SESSION_ISOLATION` |
| 上传 50 MB 文件被浏览器拦下 | `.streamlit/config.toml` 的 `server.maxUploadSize` 被改小了 |
| 检索报错"向量模型不可用" | `EMBEDDING_*` 三项不对，或服务额度用尽 |
| 同事看到你的知识库 | `AHAU_SESSION_ISOLATION` 没生效（地址栏没有 `?ws=`），检查 Secrets 后 Reboot app |
