# deal-hunter · 捡漏雷达

收集各正规优惠站的低价和 bug 价，供定时任务汇总推送。纯 Python 标准库，无需安装依赖。

```bash
python3 deal_hunter.py              # 只报新出现的（去重状态在 state/seen.db）
python3 deal_hunter.py --all        # 调试：忽略去重
python3 deal_hunter.py --no-enrich  # 不打开帖子页复核，更快
```

输出：`out/digest.*`（本次新出现的）、`out/recent.*`（最近 12 小时累积，定时任务读这个）、`out/shortlist.json`。

GitHub Actions（`.github/workflows/scrape.yml`）每 2 小时自动运行，把结果和去重状态提交回仓库；也可以在 Actions 页面手动点 Run workflow。

## 工作方式
1. **抓**：并发读取各站公开 RSS（robots.txt 允许），约 2 秒。
   来源：Mydealz、Preisjäger、Dealabs、HotUKDeals、Slickdeals、Fly4free、The Flight Deal。
2. **判**：Pepper 系站点的 **° 热度**是大量用户投票的结果，是判断"真低价"最可靠的信号；Slickdeals 用 Thumb Score。
   另外按价格错误关键词（Preisfehler / price error / erreur de prix…）、长期关注清单（始祖鸟、TNF）、电子产品、机票、餐饮分区。
3. **复核**：对每区候选打开帖子页，读出是否过期、**别家最低价**（用它算降幅，而不是帖子自称的原价）和站方参考价，过期的直接剔除。
4. **去重**：跨站同一条合并；推过的 30 天内不再推。
5. **AI 只复核筛出来的几条**，并补查爬虫够不到的小红书、Booking 等，流程见 [TASK.md](TASK.md)。

## 调整
全部在 `config.json`：增减来源、关注品牌、关键词、热度阈值、每区条数。

## 不抓的来源
- Secret Flying：服务器明确拒绝自动访问（403）。
- 小红书、携程、去哪儿、识货：需要登录或 App，没有公开接口，交给 AI 在浏览器里查。
