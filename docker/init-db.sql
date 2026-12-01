CREATE EXTENSION IF NOT EXISTS vector;

SELECT 'CREATE DATABASE deep_teaching_test'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'deep_teaching_test')\gexec

\connect deep_teaching_test
CREATE EXTENSION IF NOT EXISTS vector;
