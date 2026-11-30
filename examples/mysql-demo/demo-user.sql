-- Runs after Chinook_MySql.sql on the container's first start.
-- Demo-only credentials. The user's only privilege is SELECT on the Chinook
-- database. Like every MySQL account, it can still read the metadata MySQL
-- shows every user, such as information_schema.
CREATE USER 'chinook_reader'@'%' IDENTIFIED BY 'chinook_reader';
GRANT SELECT ON `Chinook`.* TO 'chinook_reader'@'%';
