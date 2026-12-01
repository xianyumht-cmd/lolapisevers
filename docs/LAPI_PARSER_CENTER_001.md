# LAPI-PARSER-CENTER-001

## 目标

把 `lolapisevers` 中直接访问第三方 API 的功能统一迁移到可配置的请求与响应解析系统。GroupGuard 插件只负责命令识别、参数传递与结果交付；第三方请求、字段解析、命中判定、缓存、降级与最终文本由 Windows 内网接口完成。

## 用户可见输出原则

群消息、转发消息和图片不得出现第三方域名、Provider 名称、`by` 字段或“接口来源”。管理员调试页面可以查看脱敏后的请求与原始响应，但 Token、Cookie、Authorization、API Key 和密码不得返回浏览器或写入日志。

## 第一阶段

1. 建立通用请求构造器，支持 GET、POST、Query、Headers、Form、JSON Body、参数占位符和 Secret 引用。
2. 建立通用响应解析器，支持 JSON 路径、多候选路径、值转换、条件判定、数组记录和模板渲染。
3. 修复封号查询丢失 `ban_reason` 的生产问题。
4. 在 6178 增加解析中心管理 API 与独立 WebUI 页面。
5. 配置默认不接管生产流量；现有 `LOL_BAN_PROVIDERS_JSON` 保持兼容。
6. 保存采用 Schema 校验、测试预览、备份和原子替换。

## 第二阶段

将骗子查询和同行查询迁移到通用解析器，替代当前固定字段和关键字猜测逻辑；支持多条举报记录、原因、时间、证据、金额和状态的可配置解析与合并去重。

## 第三阶段

将举报骗子和举报同行扩展为“本地可靠落盘 + 可配置第三方提交”。支持案件号、审核状态、回执说明、失败待补交和幂等控制。查询 Provider 和举报 Provider 使用不同策略，避免重复举报。

## 封号首个验收样例

输入：

```text
查封号 97077000
```

必须包含：

```text
封禁原因：游戏环境异常：检测到违规软件加载
```

不得包含：

```text
q.lolmap.cn
Provider
接口来源
by
```

机器可读计划见 `docs/LAPI_PARSER_CENTER_001_PLAN.json`。

## JSON 体 Provider 写法

POST JSON 接口应把参数放在 `request.json` 中，不要同时配置重复的 `request.form`。例如：

```json
{
  "id": "lolban-cha",
  "enabled": false,
  "request": {
    "method": "POST",
    "url": "https://cha.lolmap.cn/api/league/ban-check",
    "headers": {
      "Token": "$secret:CHA_LOLMAP_API_KEY"
    },
    "json": {
      "qq": "$qq"
    },
    "timeout_seconds": 10
  },
  "parser": {
    "success": {
      "path": "status",
      "op": "eq",
      "value": 1
    },
    "outcomes": [
      {
        "name": "clear",
        "when": {
          "path": "msg",
          "op": "contains",
          "value": "正常"
        }
      },
      {
        "name": "hit",
        "when": {
          "path": "msg",
          "op": "regex",
          "value": "封禁|冻结|封停|封号"
        }
      }
    ],
    "default_outcome": "unknown"
  }
}
```

`$secret:CHA_LOLMAP_API_KEY` 在服务端从环境变量解析，不能把真实 Token 写进配置模板。JSON Provider 的请求体已经包含 `qq` 时，不要再用 `fields.qq` 校验上游回传账号；某些接口不返回该字段，强制映射会把有效响应误判为“上游账号与查询账号不一致”。`LolBanProvider` 对带 JSON 体的非 GET 请求不会额外注入 form 参数，避免 `requests` 因同时收到 `data` 和 `json` 而丢弃 JSON 体。
