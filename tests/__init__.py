"""测试包级隔离：把用户配置目录指到一次性临时目录。

开发机的真实 ~/.config/xiaoyu 里往往有 mcp.json、schema 缓存、用户级 .env——
不隔离的话本机的 MCP server / 配置会混进 Toolbox 和 load_server_specs，
测试变成"干净机器上必过、开发机上莫名失败"。集中在包入口做一次，
胜过每个用例各自 patch user_config_dir（漏一个就复发）。

user_config_dir() 在调用时才读环境变量，所以这里改 env 对所有导入顺序都生效；
个别用例（test_user_config）自己 patch/pop 这些变量时照常覆盖此基线。
"""

import atexit
import os
import tempfile

_isolated = tempfile.TemporaryDirectory(prefix="xiaoyu-test-config-")
atexit.register(_isolated.cleanup)
#  posix 走 XDG_CONFIG_HOME，Windows 走 APPDATA，两个都指过去
os.environ["XDG_CONFIG_HOME"] = _isolated.name
os.environ["APPDATA"] = _isolated.name

#  用例里大量走 cli.main：启动期临时目录清扫会去扫开发机真实的 $TMPDIR，
#  测试不该有这种外溢副作用——标记为已跑过。清扫本身在 test_tempdirs 里对假 root 测。
from xiaoyu import tempdirs as _tempdirs  # noqa: E402

_tempdirs._sweep_started = True

#  新版本提示会联网查 PyPI、往配置目录写缓存：用例一律关着跑，测它的用例自己开
os.environ["XIAOYU_UPDATE_CHECK"] = "0"
#  走 cli.main 的用例会真的 load_dotenv：测试从仓库根跑，当前目录与仓库根的 .env 就是
#  开发者的真配置，读进 os.environ 后没人还原，后面没清空环境的用例跟着红（本机配了
#  引用钥匙串的网关时，一个只想测输出上限的用例报「API key 未设置」）。指到一个不存在
#  的文件，自动发现整个关掉；测发现顺序的用例自己 pop 掉它，并把仓库根指到临时目录
os.environ["XIAOYU_ENV_FILE"] = os.path.join(_isolated.name, "没有这个文件.env")
#  开发机上为日常使用设的技能停用清单不该漏进测试：扫描结果会少东西
os.environ.pop("XIAOYU_SKILLS_DISABLED", None)

#  开发机平时开着代理：HTTP(S)_PROXY / ALL_PROXY 漏进来的话，打 127.0.0.1 的
#  假 server 用例、代理诊断的 stderr 断言都会随机器而变。统一清掉，要代理的用例
#  自己设（见 test_netproxy）。Windows 的环境变量大小写不敏感，逐个 pop 两种写法无害
for _name in list(os.environ):
    if _name.lower() in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}:
        os.environ.pop(_name, None)
