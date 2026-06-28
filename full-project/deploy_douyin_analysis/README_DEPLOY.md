# 部署说明

这是一个纯静态网页，服务器只需要能托管静态文件。

## 文件

- `index.html`
- `douyin_comments_1000.csv`
- `douyin_detail_imgs/detail_0.jpg`
- `douyin_detail_imgs/detail_1.jpg`
- `douyin_detail_imgs/detail_2.jpg`
- `douyin_detail_imgs/detail_3.jpg`

## Nginx 示例

把整个目录上传到：

```bash
/var/www/douyin-analysis
```

Nginx 配置：

```nginx
server {
    listen 80;
    server_name your-domain.com;

    root /var/www/douyin-analysis;
    index index.html;

    location / {
        try_files $uri $uri/ /index.html;
    }

    location ~* \.(csv|jpg|jpeg|png|html|css|js)$ {
        expires 1h;
        add_header Access-Control-Allow-Origin *;
    }
}
```

重载：

```bash
sudo nginx -t
sudo systemctl reload nginx
```

## 宝塔/面板

新建一个静态网站，把本目录里的文件上传到网站根目录即可。
