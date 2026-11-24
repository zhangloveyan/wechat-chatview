# chatview

微信聊天记录的本地只读查看器 + AI 汇总工作台。

从微信 PC 端**正在使用的**库增量同步到本地明文副本，微信用着的时候也能看，2 秒内同步。全程只读，不会向微信写任何东西。

## 快速开始

```
scripts\setup-env.bat      一次性：建 .venv、装依赖
scripts\start.bat          启动（前台，看日志）
```

浏览器打开 <http://127.0.0.1:8899/>

日常用：

| 命令 | 用途 |
|---|---|
| `scripts\start.bat` | 启动；已在运行则只提示，不重复起 |
| `scripts\start.bat --restart` | 改了代码后重启 |
| `scripts\start-bg.bat` | 后台静默常驻（关掉终端也在） |
| `scripts\stop.bat` | 停止（会校验进程身份再杀） |

## 目录

```
chatview/
├── backend/      服务端：同步、HTTP、AI、调度、监控、看门狗
├── frontend/     页面：index.html / app.js / style.css / mock.js
├── scripts/      启动与环境脚本
├── tools/        页面自检与截图（playwright）
├── docs/         README 详版 / TODO / 审查提示词
├── prototype/    页面原型（只留最新版）
├── runtime/      运行时产物：logs/ 与 data/（不进 git）
├── config/       ai_config.json（含密钥，不进 git）
└── .venv/        项目自己的虚拟环境（不进 git）
```

## 文档

- [docs/README.md](docs/README.md) —— 完整技术说明：同步原理、接口、判据、已知边界
- [docs/TODO.md](docs/TODO.md) —— 待解决、简化候选、待观察项

## 改了代码之后

`start.bat` 前台运行会直接看到报错。要重启：

```
scripts\start.bat --restart
```

后台模式改代码后必须显式重启，因为它不会自动重载：

```
scripts\stop.bat && scripts\start-bg.bat
```

## 注意

- `config/ai_config.json` 里有明文 API Key，不要提交、不要外传
- `runtime/data/` 里有 AI 汇总正文（含聊天内容）
- `cache/` 是解密后的明文库副本，同样敏感
- 以上三项都已在 `.gitignore` 里
