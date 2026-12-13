import os
from datetime import datetime
import asyncpg
from dotenv import load_dotenv

load_dotenv()


class Database:
    def __init__(self):
        self.pool = None

    async def connect(self):
        try:
            db_url = os.getenv("DATABASE_URL")
            if db_url:
                self.pool = await asyncpg.create_pool(dsn=db_url)
            else:
                self.pool = await asyncpg.create_pool(
                    user=os.getenv("DB_USER", "postgres"),
                    password=os.getenv("DB_PASSWORD", "admin123"),
                    database=os.getenv("DB_NAME", "zaplabels"),
                    host=os.getenv("DB_HOST", "localhost"),
                    port=int(os.getenv("DB_PORT", 5432)),
                )
            await self.create_tables()
            print("✅ PostgreSQL connected successfully!")
        except Exception as e:
            print(f"❌ Database connection failed: {e}")
            raise

    async def create_tables(self):
        async with self.pool.acquire() as conn:
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS orders (
                    id SERIAL PRIMARY KEY,
                    order_id VARCHAR(50) UNIQUE,
                    user_id BIGINT,
                    country VARCHAR(50),
                    carrier VARCHAR(50),
                    service VARCHAR(50),
                    amount DECIMAL(10,2),
                    status VARCHAR(20) DEFAULT 'pending',
                    file_path VARCHAR(255),
                    weight VARCHAR(50),
                    tracking_number VARCHAR(100),
                    payment_id VARCHAR(100),
                    folder_name VARCHAR(50),
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Safe migrations for existing deployments
            for col_def in (
                "weight VARCHAR(50)",
                "tracking_number VARCHAR(100)",
                "payment_id VARCHAR(100)",
                "folder_name VARCHAR(50)",
            ):
                await conn.execute(f"ALTER TABLE orders ADD COLUMN IF NOT EXISTS {col_def}")

            await conn.execute("""
                CREATE TABLE IF NOT EXISTS warehouses (
                    id SERIAL PRIMARY KEY,
                    name VARCHAR(100),
                    address TEXT,
                    postcode VARCHAR(20),
                    country VARCHAR(50),
                    carrier VARCHAR(50),
                    latitude DECIMAL(10,8),
                    longitude DECIMAL(11,8)
                )
            """)
            print("✅ Tables created/verified")

    async def save_order(self, data):
        try:
            async with self.pool.acquire() as conn:
                order_id = data.get("order_id")
                if not order_id:
                    timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
                    order_id = f"ZAP-{timestamp}-{data['user_id']}"

                amount = data.get("amount", data.get("price", 0))
                await conn.execute(
                    """
                    INSERT INTO orders (
                        order_id, user_id, country, carrier, service,
                        amount, status, file_path, weight, tracking_number,
                        payment_id, folder_name
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
                    ON CONFLICT (order_id) DO UPDATE SET
                        status = EXCLUDED.status,
                        file_path = COALESCE(EXCLUDED.file_path, orders.file_path),
                        weight = COALESCE(EXCLUDED.weight, orders.weight),
                        tracking_number = COALESCE(EXCLUDED.tracking_number, orders.tracking_number),
                        payment_id = COALESCE(EXCLUDED.payment_id, orders.payment_id),
                        folder_name = COALESCE(EXCLUDED.folder_name, orders.folder_name)
                    """,
                    order_id,
                    data["user_id"],
                    data.get("country", "United Kingdom"),
                    data["carrier"],
                    data["service"],
                    amount,
                    data.get("status", "pending"),
                    data.get("file_path"),
                    data.get("weight"),
                    data.get("tracking_number"),
                    data.get("payment_id"),
                    data.get("folder_name"),
                )
                print(f"✅ Order saved: {order_id}")
                return order_id
        except Exception as e:
            print(f"❌ Error saving order: {e}")
            return None

    async def get_orders(self, limit=30):
        try:
            async with self.pool.acquire() as conn:
                rows = await conn.fetch(
                    "SELECT * FROM orders ORDER BY created_at DESC LIMIT $1",
                    limit,
                )
                return rows
        except Exception as e:
            print(f"❌ Error fetching orders: {e}")
            return []

    async def update_order_status(self, order_id, status, file_path=None, payment_id=None):
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(
                    """
                    UPDATE orders
                    SET status = $1,
                        file_path = COALESCE($2, file_path),
                        payment_id = COALESCE($3, payment_id)
                    WHERE order_id = $4
                    """,
                    status,
                    file_path,
                    payment_id,
                    order_id,
                )
                print(f"✅ Order {order_id} status updated to {status}")
                return True
        except Exception as e:
            print(f"❌ Error updating order: {e}")
            return False

    async def get_order_by_id(self, order_id):
        try:
            async with self.pool.acquire() as conn:
                return await conn.fetchrow("SELECT * FROM orders WHERE order_id = $1", order_id)
        except Exception as e:
            print(f"❌ Error fetching order: {e}")
            return None


db = Database()
