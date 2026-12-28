# 桌面应用图标

`AppIcon.svg` 是图标的源文件：一块近白的圆角方块（占画布 88%，四周透明，不带投影），上面是
小羽这一系的标准羽毛，蓝到紫的渐变。标准羽毛的矢量源在仓库的 `docs/assets/feather.svg`，
这里的路径与它相同。

`AppIcon.png`（1254×1254）由它转出，构建时按各尺寸缩放合成 icns；工作台侧栏和空白页共用的
`web/logo.png` 再由 PNG 缩到 256。改了源文件后两份一起重新生成：

```bash
rsvg-convert -w 1254 AppIcon.svg -o AppIcon.png
sips -z 256 256 AppIcon.png --out ../../web/logo.png
```

构建时的尺寸转换不改图形，输出在被忽略的 `local-results/`。
