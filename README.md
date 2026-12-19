# 原生 GPT 生图

版本 1.0.0 · 服务商：词元 SubNest（api.subnest.top）

## 能力

| 需求 | 路线 | 交付 |
|---|---|---|
| 高质量插画、海报、头像 | 图像模型位图 | PNG / JPEG / WebP |
| GIF 动图 | 图像模型 2.6 | 多帧 GIF 原文件 |
| 图标、logo、图表、UI 元素 | 代码模型直写 | 可编辑 SVG |
| 动画插画、视差场景 | 代码模型直写 | 自包含 HTML（内嵌 SVG） |

## 环境

- Python 3.10+、Pillow 11+
- 支持 macOS、Windows、Linux

## 效果示例

开通前可先看真实成品（位于 `assets/`）：

```sh
python3 -B scripts/image_client.py examples
```

包含两张位图插画、一份矢量插画预览及其可编辑 SVG 源文件、一份可动画 HTML。示例为实际生成效果，具体结果随提示词、模型和上游状态变化。

## 首次配置

```sh
# 检查环境与密钥状态
python3 -B scripts/setup.py --check

# 隐藏输入密钥并保存到本机（macOS 钥匙串 / Windows 凭据管理器）
python3 -B scripts/setup.py --set-key

# 只读确认可用型号
python3 -B scripts/image_client.py models
```

也可设置环境变量 `SUBNEST_IMAGE_API_KEY`。密钥不会上传到对话，不从其他应用读取。

## 使用

直接说出画面需求。需要决策时，技能会弹出选择卡并允许自定义，不通过多轮问答确认。生成前会说明型号、尺寸、格式、参考图数量与计费。

```sh
# 位图插画
python3 -B scripts/image_client.py generate --prompt '清晨海面上的白帆' --prefix sail

# 参考图头像
python3 -B scripts/image_client.py edit --prompt '保持五官，改成温暖绘本风' --image portrait.jpg --prefix avatar

# GIF 动图
python3 -B scripts/image_client.py generate --format gif --num-frames 8 --prompt '纸船随水波起伏' --prefix boat

# 矢量图标
python3 -B scripts/svg_code.py '简洁的帆船矢量图标' --prefix boat-icon

# 动画 HTML
python3 -B scripts/html_animation.py '鹈鹕在海边骑车，海鸥飞翔' --prefix scene
```

## 计费与售后

按量计费，费用、适用范围与实际结算以官网控制台为准。

费用、用量、账单问题先查 [使用记录](https://api.subnest.top/usage)，再由用户本人通过控制台客服渠道反馈。

## 隐私

- 密钥保存在本机钥匙串、凭据管理器或环境变量，不进对话、不进日志。
- 签名图片链接只保存在本机任务记录，成功或关闭后清除。
- 不打印原始响应、密钥或素材内容。
