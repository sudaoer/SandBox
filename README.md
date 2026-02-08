# SandBox

毕设使用的本地代码执行沙盒，目标是可部署在任何linux机器上而不依靠e2b等云服务

sandbox文件夹和build_docker_images.py来自https://github.com/bigcode-project/bigcodearena

我是很难想象这群人经历了怎样的折磨才写出来这样的sandbox，到处是重试

改改还能用，受着吧

受不了一点，这个库因为是针对单文件测试场景设计的所以在docker不可用时会重建一个，这用鸡毛啊