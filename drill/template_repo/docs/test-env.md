# 测试环境接口验证说明

本文档说明在本地或测试环境验证门店盘点服务 HTTP 接口的步骤。

## 1. 运行自动化单元测试

```bash
python -m unittest discover -s tests -v
```

## 2. 启动 HTTP 服务并调用接口

```bash
python -m app.server
```

1. 新增盘点项（店员角色）：

```bash
curl -s -X POST http://127.0.0.1:8080/api/inventory/items \
  -H "Content-Type: application/json" \
  -H "X-User-Role: clerk" \
  -d '{"sku":"SKU-100","name":"鲜牛奶","store_code":"ST-01","quantity":1,"unit_price":"19.95"}'
```

2. 查询列表与按门店汇总：

```bash
curl -s http://127.0.0.1:8080/api/inventory/items
curl -s http://127.0.0.1:8080/api/inventory/summary
```

3. 导出盘点明细（需店长角色）：

```bash
curl -s -H "X-User-Role: manager" "http://127.0.0.1:8080/api/inventory/export?format=csv"
```
