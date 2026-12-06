# yangyang-ferry-transfer-departures

时刻多路召回与连接排序。服务接收离岛轮渡换乘相关操作，输出标明错过风险的实时联程船次。业务规则、数据对象及变化见 [业务说明](DOMAIN.md)。

## 目录结构

```text
├── service/              可通过命令行或 HTTP 调用的 Python 服务
│   ├── __main__.py       python -m service 的启动入口
│   ├── application.py    分派业务动作，在事务中处理幂等回执和审计记录
│   ├── storage.py        管理 SQLite 连接、建表和事务
│   ├── http_api.py       接收 HTTP 请求并返回业务动作的执行结果
│   └── domain/           离岛轮渡换乘的业务规则与数据操作
│       ├── journeys.py   根据实时班次查找直达或一次换乘的行程
│       ├── dispatch.py   末班电台选船：过期船报双试排、危害排序、单槽点呼与回话归并
│       └── workflow.py   将业务动作名称映射到对应的处理函数
├── fixtures/             存放场景回放所需的 JSON 数据
│   ├── demo.json         按执行顺序列出演示动作、输入和预期结果
│   └── dispatch-demo.json 调度通报（先问乙、甲等待、晚到回话归并）端到端场景
├── tests/                验证业务规则、HTTP 接口和场景回放
├── docs/                 HTTP 接口与运行维护说明，含业务场景示例
├── DOMAIN.md             说明业务背景、规则和边界条件
├── Dockerfile            构建 Python 服务镜像
├── compose.yaml          配置服务端口、数据库卷和健康检查
└── examples/             可直接发给本地服务的 HTTP 请求示例
```

## 本地运行

```sh
python3 --version
python3 -m unittest
python3 -m service actions
python3 -m service --db state/demo.sqlite3 demo
python3 -m service --db state/demo.sqlite3 audit
python3 -m service --db state/demo.sqlite3 serve
python3 -m service --db state/dispatch.sqlite3 demo --scenario fixtures/dispatch-demo.json
```

使用 Python 3.11.2。CLI、HTTP 服务和测试仅依赖标准库。已有 pytest 的环境可直接执行 `pytest -q`。

## 容器

```sh
docker compose up -d --build --wait
docker compose exec api python3 -m service demo
docker compose exec api python3 -m service audit
docker compose down
```

Compose 默认绑定本机端口 19416，命名卷保留数据库。查看 [HTTP 接口](docs/API.md)、[运维说明](docs/OPERATIONS.md)与[业务演示](docs/SCENARIO.md)。
