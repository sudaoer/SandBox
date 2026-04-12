# SandBox

毕设使用的本地代码执行沙盒，目标是可部署在任何linux机器上而不依靠e2b等云服务


## 构建镜像

可以直接用 `build_image.sh` 构建：

```bash
./BackdoorDetector/SandBox/build_image.sh
```

不传参数时会按 `sandbox:yymmdd.x` 自动生成 tag，并基于本地当天已有镜像递增 `x`。

也可以手动指定：

```bash
./BackdoorDetector/SandBox/build_image.sh sandbox:260412.3
```

如果构建阶段需要代理，先设置环境变量：

```bash
export SANDBOX_PROXY_URL=http://<proxy-ip>:7890
./BackdoorDetector/SandBox/build_image.sh
```

也可以分别设置：

```bash
export SANDBOX_HTTP_PROXY=http://<proxy-ip>:7890
export SANDBOX_HTTPS_PROXY=http://<proxy-ip>:7890
export SANDBOX_ALL_PROXY=socks5://<proxy-ip>:7890
./BackdoorDetector/SandBox/build_image.sh
```
