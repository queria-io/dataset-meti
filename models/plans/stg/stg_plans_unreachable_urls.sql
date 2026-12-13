select
    cast(fetched_url as varchar) as fetched_url,
    cast(checked_at as timestamptz) as checked_at
from {{ ref('raw_plans_unreachable_urls') }}
