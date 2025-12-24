# Simon Dashboard

Simon Dashboard 是一个用于训练指标/输出数据浏览与分析的轻量级服务，包含后端 FastAPI 服务和前端静态页面。

## 目录结构
- `dashboard/config`: 配置与加载逻辑
- `dashboard/data_parse`: 目录扫描与增量索引
- `dashboard/ingest`: 数据清洗/入库流程
- `dashboard/normalizer`: 层级聚合与数值处理
- `dashboard/service`: API 服务与路由
- `dashboard/web`: 前端页面与静态资源
- `dashboard/tasks`: 后台重建索引任务

## 快速启动
在仓库根目录 `simon` 下运行：

```bash
uvicorn dashboard.service.routers:create_app --factory --host 127.0.0.1 --port 8090 --reload --log-level info
```

打开浏览器访问：`http://127.0.0.1:8090`

## 配置说明
默认会使用 `./outputs` 作为数据根目录；也可以传入 JSON 配置文件路径：

```bash
uvicorn dashboard.service.routers:create_app --factory --host 127.0.0.1 --port 8090 --reload --log-level info --config dashboard.json
```

示例配置：

```json
{
  "root_dir": "outputs",
  "path_template": "{step}/{rank}/",
  "files": [],
  "separator": ".",
  "default_slug": null,
  "metadata": {}
}
```

## 数据目录约定
默认路径模板为 `{step}/{rank}/`，每个叶子目录下放置 JSON 统计文件（为空时会读取全部 `*.json`，但会忽略以下划线开头的文件）。
