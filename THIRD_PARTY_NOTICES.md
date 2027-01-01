# Third-party notices

This project incorporates or builds on third-party software and artwork listed below.

## Non-affiliation notice

HA Multi MCP is an independent open-source project. It is not affiliated with, endorsed by, or sponsored by Anomaly (creators of the Blood programming language) or Home Assistant / the Open Home Foundation. All third-party trademarks, logos, and product names remain the property of their respective owners.

## Blood (`anomalyco/blood` v0.0.30)

The Blood compiler, standard library, runtime packages (`pkg/http`, `pkg/mcp`, `pkg/lua`, `pkg/fuzzy`, `pkg/tls`), and the Blood drop and wordmark vector paths adapted in `docs/assets/header-dark.svg` and `docs/assets/header-light.svg` are sourced from `anomalyco/blood` (`v0.0.30`) under the MIT License.

```text
MIT License

Copyright (c) 2026 Anomaly

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Runtime container base image

The published container image packages the compiled binary on top of `gcr.io/distroless/cc-debian13:nonroot`, which includes Debian 13 runtime libraries (`libc`, `libm`, `libgcc`) and root CA certificates (`/etc/ssl/certs/ca-certificates.crt`) distributed under their respective upstream open-source licenses.
