\set ON_ERROR_STOP on

SELECT 'CREATE ROLE corpus_chunks_writer LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
  NOREPLICATION NOBYPASSRLS'
WHERE to_regrole('corpus_chunks_writer') IS NULL
\gexec
GRANT rds_iam TO corpus_chunks_writer;
SELECT 'CREATE ROLE corpus_chunks_reader LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
  NOREPLICATION NOBYPASSRLS'
WHERE to_regrole('corpus_chunks_reader') IS NULL
\gexec
GRANT rds_iam TO corpus_chunks_reader;

SELECT 'CREATE DATABASE tollchat_documents'
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'tollchat_documents')
\gexec
REVOKE ALL ON DATABASE tollchat_documents FROM PUBLIC;
GRANT CONNECT ON DATABASE tollchat_documents TO corpus_chunks_writer, corpus_chunks_reader;

\connect tollchat_documents

CREATE EXTENSION IF NOT EXISTS vector;
CREATE SCHEMA IF NOT EXISTS corpus;
GRANT USAGE, CREATE ON SCHEMA corpus TO corpus_chunks_writer;
GRANT USAGE ON SCHEMA corpus TO corpus_chunks_reader;
