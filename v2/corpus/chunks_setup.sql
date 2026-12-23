\set ON_ERROR_STOP on

CREATE ROLE corpus_chunks_writer LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
  NOREPLICATION NOBYPASSRLS;
GRANT rds_iam TO corpus_chunks_writer;

CREATE DATABASE tollchat_documents;
REVOKE ALL ON DATABASE tollchat_documents FROM PUBLIC;
GRANT CONNECT ON DATABASE tollchat_documents TO corpus_chunks_writer;

\connect tollchat_documents

CREATE EXTENSION vector;
CREATE SCHEMA corpus;
GRANT USAGE, CREATE ON SCHEMA corpus TO corpus_chunks_writer;
