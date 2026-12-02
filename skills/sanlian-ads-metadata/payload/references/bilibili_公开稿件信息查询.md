# Bilibili 公开稿件信息查询

此 reference 用于根据 BVID 或 B 站播放链接查询稿件的公开信息，包括 avid、bvid、UP 主信息、标题、简介、封面和分 P。该接口是 B 站公开接口，不属于三连 MAPI；无需 Access Token、广告账户或签名。

## 接口信息

| 项目 | 内容 |
|---|---|
| 请求方法 | GET |
| 请求地址 | `https://api.bilibili.com/x/web-interface/view` |
| 鉴权方式 | 公开接口，无需签名 |

## 请求参数

| 字段 | 类型 | 必填 | 参数说明 |
|---|---|---|---|
| bvid | string | 是 | 稿件 BVID，例如 `BV1GpC7BCE74` |

## 请求示例

```bash
curl --location --request GET \
  'https://api.bilibili.com/x/web-interface/view?bvid=BV1GpC7BCE74'
```

## 返回结构

接口返回字段很多，常用公开信息如下：

| 字段路径 | 类型 | 用途 |
|---|---|---|
| `code` | integer | `0` 表示成功。非 0 时停止并把 `message` 告知用户。 |
| `message` | string | 接口状态说明。 |
| `data.bvid` | string | BVID。 |
| `data.aid` | integer | 稿件 avid。按字符串保存，避免长整型精度丢失。 |
| `data.pic` | string | 视频封面 URL。 |
| `data.title` | string | 稿件标题。 |
| `data.desc` | string | 稿件简介。 |
| `data.owner.name` | string | UP 主名称。 |
| `data.owner.mid` | integer | UP 主 mid。 |
| `data.cid` | integer | 默认分 P 的 cid。通常用于辅助识别稿件。 |
| `data.pages[]` | array | 分 P 信息，包括各分 P 的 cid、标题、时长、尺寸等。 |

## 使用流程

1. 从用户输入中提取 BVID。支持直接 BVID，也支持 `https://www.bilibili.com/video/{bvid}` 形式的播放链接。
2. 调用本公开接口并检查 `code`。非 `0` 时报告 `message`，不要用猜测值补齐结果。
3. 按用户需要返回 `aid`、`bvid`、UP 主、标题、简介、封面、分 P 等公开信息；长 ID 按字符串保存。
4. 查询任务到此完成，不追加广告账户查询或其他 MAPI 调用。

如果用户另外明确要求把这些公开信息用于创意内容，再执行以下可选步骤：

1. 询问用户是否复用该视频的封面、标题和 UP 主名称。用户不同意时，要求其提供指定内容。
2. 用户同意复用时：
   - 检查标题和 UP 主名称是否满足创意保存字段限制；
   - 如不满足，询问用户是丢弃、截断、替换，还是使用新文案，不得静默改写；
   - 使用 `bilibili-sanlian-ads-materials` 的图片 URL 导入能力，将 `data.pic` 转成图片素材 ID；
   - 使用本接口返回的稿件公开信息组装用户已经确认的后续内容。
3. 如果后续处理报错，停止并报告实际错误。不要擅自换稿件、换封面或改文案。

## 注意事项

- 本接口只提供公开稿件信息，不返回广告账户授权、素材登记或可投放状态。只有用户另行提出相应广告业务需求时，才调用对应 MAPI 接口；不得因为完成本查询而自动追加 MAPI 调用。
- 返回的 `data.pic` 可能是 `http://` 链接。优先按素材接口要求处理；如果图片 URL 导入失败，再尝试规范化为 `https://` 或要求用户提供可用封面。
- 稿件标题可能超出创意标题长度，UP 主名称也可能超出创意描述长度或包含不可用字符。发现不合规时必须让用户确认处理方式。
- 长整型 ID（如 `aid`、`cid`、`owner.mid`）在 JavaScript 等运行环境中可能丢失精度，落地数据时优先按字符串保存。
