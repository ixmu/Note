# ocserv.sh Debian x64 12)
```
bash <(wget --no-check-certificate --no-cache -4 -qO- "https://raw.githubusercontent.com/ixmu/Note/refs/heads/master/ocserv/ocserv_install.sh")
```

# 性能 / 跨境体验优化（ocserv 1.6.0 + openconnect v9.21 实测）
```
ocserv/ocserv/PERFORMANCE.md        # 实测数据、结论与反直觉发现
ocserv/ocserv/ocserv.conf            # 主配置已并入跨境优化（DTLS-PSK/TLS1.3 等）
ocserv/ocserv/perf-test.sh          # podman 性能/弱网测评脚本
ocserv/ocserv/Dockerfile.openconnect-perf  # 最新版 openconnect v9.21 测试容器
ocserv/ocserv/debug.sh              # 容器调试（已换用最新版 openconnect）
```
> 实测结论：0.5% 丢包是跨境体验头号杀手，DTLS（尤其 DTLS-PSK）在弱网
> 明显优于 TCP-only；纯低丢包高 RTT 链路 TCP-only 反而更快，切勿盲目禁用 DTLS。

# 使用 BBR 加速纯 TCP 模式的流量
```
bash <(wget --no-check-certificate -qO- 'https://raw.githubusercontent.com/moeclub/apt/master/bbr/bbr.sh')

```
# 推荐Docker运行
```
docker run --name ocserv --privileged --restart always -e "NoRoute=abc:123" -d -p 443:443 ocserv/ocserv
docker run --name ocserv --privileged --restart always -v /mnt/ocserv:/mnt -d -p 443:443 ocserv/ocserv
docker run --name ocserv --privileged --restart always -v /etc/ocserv:/etc/ocserv -v /etc/dnsmasq.d:/etc/dnsmasq.d --network podmanv6 -d -p 2443:443 ocserv/ocserv
docker run --privileged --rm -it -p 443:443/tcp -p 443:443/udp ocserv/ocserv

```
