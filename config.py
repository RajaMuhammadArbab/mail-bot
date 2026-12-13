import os
from dotenv import load_dotenv

load_dotenv()

class Config:
    BOT_TOKEN = os.getenv("BOT_TOKEN", "")
    ADMIN_ID = int(os.getenv("ADMIN_ID", "8619429877"))

    # Pricing (GBP)
    PRICING = {
        "UK": {
            "FTID": 15,
            "LIT": 20,
            "RM_RTS": 20,
            "Receipt": 5
        }
    }

    # UK Carriers
    UK_CARRIERS = ["Royal Mail", "Evri"]
    
    # Countries
    COUNTRIES = ["United Kingdom"]
