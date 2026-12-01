# pairwise-reader-offline-prewarm

## 领域

应用开发

## 主题

阅读器排版预占与离线预热

## 说明

排版按占位高度预留、下载按并发配额、缓存按版本校验。

## 目录

- `full/__init__.py`
- `full/reader.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_reader.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
