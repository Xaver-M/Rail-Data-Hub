-- New rail crawler 12/2026 (crawlers/mav): operator metadata.
-- Run once: psql -U <user> -d rail_data -f database/migrations/2026_12_mav.sql

INSERT INTO operator_meta (operator, mode, display_name, is_low_cost) VALUES
    ('mav', 'rail', 'MÁV', FALSE)
ON CONFLICT (operator) DO NOTHING;
