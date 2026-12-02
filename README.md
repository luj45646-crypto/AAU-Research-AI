# AAU Research AI · 科研工作台（公网演示版）

面向科研场景的 Streamlit 工作台：对话式科研助手、知识库（RAG）检索、Skill 能力、
工具与 MCP 接入、报告导出。本仓库是**公网演示实例**的部署副本，
只包含运行必需的文件（源码 + 依赖清单 + 界面资源 + 一份示例资料）。

- 入口：`app.py`
- 运行环境：Python **3.11**
- 依赖：`requirements.txt`（版本已固定为本机实测通过的版本）
- 部署步骤：见 [DEPLOY_STREAMLIT_CLOUD.md](DEPLOY_STREAMLIT_CLOUD.md)
- 演示流程：见 [JUDGE_DEMO_FLOW.md](JUDGE_DEMO_FLOW.md)

## 本地运行

```bash
python -m venv .venv
.venv\Scripts\activate          # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
copy .streamlit\secrets.toml.example .streamlit\secrets.toml   # 填模型通道的 6 个值
streamlit run app.py
```

不填 Secrets 也能启动，此时界面进入"首次配置向导"，在页面里填模型地址与密钥即可
（本机自用场景）。公网实例请用 Secrets，避免把密钥写进浏览器可写的配置。

## 这个实例的数据是怎么放的

公网实例**必须**开启会话级数据隔离（`AHAU_SESSION_ISOLATION=1`，Secrets 模板里已给）：

- 每个浏览器会话有自己的数据作用域，知识库、对话记录、上传文件、配置互不可见；
- 作用域键由 URL 的 `?ws=<hex>` 承载，缺失时服务端生成一个并写回地址栏；
  换一个 `ws` 就等于换一套数据；
- 作用域数据写在 `~/.config/AHAUResearch/sessions/<ws>/` 下，**容器重启/实例休眠后不保证留存**。

也就是说：**这是一台"体验机"，不是"存档机"**。把链接发给评委，每人打开都是干净的空库，
彼此看不到对方上传的资料 —— 这是刻意设计的安全边界，不是缺陷。

## 目录

```
app.py                    入口（页面骨架与路由）
config.py  store.py  …    配置层 / 会话库 / 知识库 / 检索等核心模块
views/                    各功能页面
assets/brand/             界面品牌资源（成品 Logo）
skills/                   随应用分发的 Skill 定义
seed/                     示例资料清单与文件（可一键初始化到知识库）
.streamlit/config.toml    端口、上传上限、主题等运行配置
requirements.txt          固定版本依赖清单
```

## 已知边界

- 单文件上传上限 **50 MB**（前端与服务端同口径）；
- 嵌入/对话调用走你配置的模型服务，公网实例的用量由该服务的额度决定；
- 本实例不接入外部数据库：按会话隔离、随会话回收，因此**不提供跨会话或跨重启的数据留存**；
- 演示用示例资料在 `seed/files/`，许可与来源见 `seed/manifest.json` 的 `demo-001` 条目。
