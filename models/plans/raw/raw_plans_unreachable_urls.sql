{# plans.py が取得できなかった（4xx が返った）URL と、最後に試した日時を、そのまま読む。 #}

select * from read_parquet('data/parquet/plans_unreachable_urls.parquet')
