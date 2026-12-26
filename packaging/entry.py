"""打包入口：PyInstaller 从这里启动程序，其余代码都在 app 包里。"""

import sys

from app.main import main

sys.exit(main())
