import os
from sqlalchemy import URL, create_engine


# 连接配置：用什么账号、连接哪个数据库
url = URL.create(
    drivername="mysql+pymysql",
    username=os.getenv("ORDERFLOW_DB_USER", "orderflow_app"),
    password=os.environ["ORDERFLOW_DB_PASSWORD"],
    host=os.getenv("ORDERFLOW_DB_HOST", "127.0.0.1"),
    port=int(os.getenv("ORDERFLOW_DB_PORT", "3306")),
    database=os.getenv("ORDERFLOW_DB_NAME", "orderflow_learning"),
    query={"charset": "utf8mb4"},
)

# 根据上面的配置创建 Engine
engine = create_engine(url, connect_args={"connect_timeout": 5, "read_timeout": 15, "write_timeout": 15})
