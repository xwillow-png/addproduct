# 只迁移“添加产品”功能给另一台 Codex

这个文档只描述“添加产品/录入产品”能力，不包含评论、会员中心、证书、奖金池等其他业务。

## 目标功能

用户粘贴抖音、淘宝、京东商品链接或完整分享口令后：

1. 点击“解析详情”
2. 后端识别平台、商品 ID、标题、分类、品牌、价格、图片
3. 如果没有识别到真实商品图，前端展示候选图，或者让用户手动上传商品主图
4. 如果没有识别到品牌名，前端要求用户手动填写品牌
5. 点击“确认录入”
6. 商品写入数据库，默认只对自己和朋友可见

## 最少需要带走的文件

必须带：

- `kanzhong_api.py`
- `member.html`

建议一起带：

- `assets/`
- `products.html`
- `product.html`
- `index.html`

如果另一台电脑只做“添加产品”功能开发，重点看前两个文件即可。

## 后端核心位置

文件：`kanzhong_api.py`

主要函数：

- `parse_product(input_text)`
- `parse_generic_product(input_text)`
- `extract_share_title(input_text, source)`
- `extract_taobao_item_id(...)`
- `extract_jd_sku_id(...)`
- `fetch_jd_mobile_detail(...)`
- `collect_product_image_candidates(...)`
- `localize_remote_product_image(...)`
- `sanitize_product_image_for_save(url)`

主要接口：

- `POST /api/products/preview`
  - 用于“解析详情”
  - 请求：
    ```json
    { "url": "商品链接或分享口令" }
    ```
  - 返回：
    ```json
    {
      "ok": true,
      "product": {
        "product_id": "...",
        "product_url": "...",
        "resolved_url": "...",
        "title": "...",
        "brand_name": "...",
        "category": "...",
        "min_price": null,
        "max_price": null,
        "image_url": "",
        "image_candidates": [],
        "source": "douyin|taobao|jd|unknown"
      }
    }
    ```

- `POST /api/products/image-upload`
  - 用于用户手动上传商品主图
  - 表单字段：`image`
  - 返回：
    ```json
    { "ok": true, "image_url": "/uploads/product-images/xxx.jpg" }
    ```

- `POST /api/products`
  - 用于“确认录入”
  - 请求：
    ```json
    { "product": { "...": "preview 返回的 product，补充 image_url 和 brand_name 后提交" } }
    ```

## 前端核心位置

文件：`member.html`

搜索这些关键词：

- `myProductLinkInput`
- `previewMyProductBtn`
- `saveMyProductBtn`
- `myProductImageInput`
- `myProductBrandInput`
- `myProductPreviewBox`
- `/api/products/preview`
- `/api/products/image-upload`
- `/api/products`

前端流程：

1. 用户输入链接到 `#myProductLinkInput`
2. 点击 `#previewMyProductBtn`
3. 调用 `/api/products/preview`
4. `renderPreview(product)` 展示解析结果
5. 缺图片时：
   - 展示 `product.image_candidates`
   - 或显示 `#myProductImageInput` 让用户上传
6. 缺品牌时：
   - 显示 `#myProductBrandInput`
7. 点击 `#saveMyProductBtn`
8. 如果用户上传了图片：
   - 先调用 `/api/products/image-upload`
   - 把返回的 `image_url` 写进 `pendingProduct.image_url`
9. 最后调用 `/api/products`

## 当前支持的平台

- 抖音：支持完整分享口令和 `v.douyin.com` 链接
- 淘宝：支持分享口令和淘宝链接，但淘宝经常拿不到真实主图，需要用户补图
- 京东：支持 `3.cn` 短链和京东分享口令
  - 京东短链常跳风控页，所以现在用 SKU 兜底
  - 能拿到商品 ID 和标题
  - 价格和主图不稳定，拿不到时让用户上传或选择候选图

## 迁移到另一台电脑怎么用

### 方式一：只复制这几个文件

把下面文件复制到新电脑同一个项目目录：

```text
kanzhong_api.py
member.html
assets/
```

然后在新电脑 Codex 里告诉它：

```text
我只要维护添加产品功能。
后端在 kanzhong_api.py。
前端在 member.html 的我的产品页面。
解析接口是 POST /api/products/preview。
上传商品图接口是 POST /api/products/image-upload。
确认录入接口是 POST /api/products。
不要改评论、证书、奖金池、会员其他功能。
```

### 方式二：复制整个项目，但只让 Codex 看添加产品功能

复制整个目录：

```text
C:\Users\Administrator\Documents\Codex\2026-06-08\github-chatgpt
```

在新电脑 Codex 里打开后，直接发：

```text
只处理添加产品功能。
请先阅读 ADD_PRODUCT_ONLY_HANDOFF.md。
不要修改其他业务模块。
```

## 数据库依赖

添加产品会写入产品表，并依赖当前登录用户。

如果新电脑只是继续部署到现在这台服务器，不需要新建数据库。

如果新电脑要独立运行，需要把数据库连接配置、产品表、用户表一起迁移，否则“确认录入”会失败。

## 部署到现在服务器的最少说明

如果另一台 Codex 继续部署到当前服务器，需要知道：

```text
静态页面部署目录：/var/www/kanzhong-douyin/
后端 API 文件：/opt/kanzhong-api/app.py
后端服务：kanzhong-api.service
```

修改后：

1. 上传 `member.html` 到 `/var/www/kanzhong-douyin/member.html`
2. 上传 `kanzhong_api.py` 到 `/opt/kanzhong-api/app.py`
3. 重启服务：
   ```bash
   python3 -m py_compile /opt/kanzhong-api/app.py
   systemctl restart kanzhong-api
   systemctl is-active kanzhong-api
   ```

## 给另一台 Codex 的一句话指令

```text
请只维护“添加产品”能力：member.html 里的我的产品录入界面，以及 kanzhong_api.py 里的 /api/products/preview、/api/products/image-upload、/api/products 三个接口。解析失败时允许用户补充品牌名和上传商品主图，确认后写入数据库。不要改评论、会员中心、证书、奖金池等其他功能。
```
