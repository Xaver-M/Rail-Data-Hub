-- New rail crawlers 12/2026 (crawlers/sncb, crawlers/westbahn): operator metadata.
-- Run once: psql -U <user> -d rail_data -f database/migrations/2026_12_sncb_westbahn.sql

INSERT INTO operator_meta (operator, mode, display_name, is_low_cost) VALUES
    ('sncb',     'rail', 'SNCB / NMBS', FALSE),
    ('westbahn', 'rail', 'WESTbahn',    FALSE)
ON CONFLICT (operator) DO NOTHING;
