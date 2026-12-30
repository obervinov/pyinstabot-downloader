"""This module contains a class for interacting with a PostgreSQL database using psycopg2"""
import os
import sys
import importlib
import json
import time
from datetime import datetime
import psycopg2
from psycopg2 import pool
from logger import log
from .tools import get_hash


def reconnect_on_exception(method):
    """
    A decorator that catches the closed cursor exception and reconnects to the database.
    """
    def wrapper(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except psycopg2.Error as exception:
            log.warning('[Database]: Connection to the database was lost: %s. Attempting to reconnect...', str(exception))
            time.sleep(5)
            try:
                self.database_connections = self.create_connection_pool()
                log.info('[Database]: Reconnection successful.')
                return method(self, *args, **kwargs)
            except psycopg2.Error as inner_exception:
                log.error('[Database]: Failed to reconnect to the database: %s', str(inner_exception))
                raise inner_exception
    return wrapper


class DatabaseClient:
    """
    A class that represents a client for interacting with a PostgreSQL database.

    Attributes:
        database_connections (psycopg2.extensions.connection): A connection to the PostgreSQL database.
        vault (object): An object representing a HashiCorp Vault client for retrieving secrets.
        db_role (str): The role to use for generating database credentials.
        errors (psycopg2.errors): A collection of error classes for exceptions raised by the psycopg2 module.
        json (json): A JSON encoder and decoder for working with JSON data to execute database migrations.

    Methods:
        create_connection_pool(): Create a connection pool for the PostgreSQL database.
        get_connection(): Get a connection from the connection pool.
        close_connection(connection): Close the connection and return it to the connection pool.
        _prepare_db(): Prepare the database by creating and initializing the necessary tables.
        _migrations(): Execute database migrations to update the database schema or data.
        _is_migration_executed(migration_name): Check if a migration has already been executed.
        _mark_migration_as_executed(migration_name, version): Inserts a migration into the migrations table to mark it as executed.
        _create_table(table_name, columns): Create a new table in the database with the given name and columns if it does not already exist.
        _insert(table_name, columns, values): Inserts a new row into the specified table with the given columns and values.
        _select(table_name, columns, **kwargs): Selects rows from the specified table with the given columns based on the specified condition.
        _update(table_name, values, condition): Update the specified table with the given values of values based on the specified condition.
        _delete(table_name, condition): Delete rows from a table based on a condition.
        _reset_stale_records(): Reset stale records in the database. To ensure that the bot is restored after a restart.
        add_message_to_queue(data): Add a message to the queue table in the database.
        get_message_from_queue(scheduled_time): Get a one message from the queue table that is scheduled to be sent at the specified time.
        update_message_state_in_queue(post_id, state, **kwargs): Update the state of a message in the queue table and move it to the processed table
                                                                 if the state is 'processed'.
        update_schedule_time_in_queue(post_id, user_id, scheduled_time): Update the scheduled time of a message in the queue table.
        get_user_queue(user_id): Get messages from the queue table for the specified user.
        get_user_processed(user_id): Get processed messages from the processed table for the specified user.
        check_message_uniqueness(post_id, user_id): Check if a message with the given post ID and chat ID already exists in the queue.
        keep_message(message_id, chat_id, message_content, **kwargs): Add a message to the messages table in the database.
        update_message_state(message_type, chat_id, state): Change only the state of a message in the messages table.
        get_users(only_allowed): Get a list of users from the users table in the database.
        get_considered_message(message_type, chat_id): Get a message with specified type and chat ID from the messages table in the database.
        add_account_info(data): Add account information to the accounts table in the database.
        get_account_info(account_name): Get the account information from the accounts table in the database.

    Rises:
        psycopg2.Error: An error occurred while interacting with the PostgreSQL database.
    """
    def __init__(self, vault: object = None, db_role: str = None) -> None:
        """
        Initializes a new instance of the Database client.

        Args:
            vault (object): An object representing a HashiCorp Vault client for retrieving secrets with the database configuration.
            db_role (str): The role to use for generating database credentials.

        Examples:
            To create a new instance of the Database class:
            >>> from modules.database import Database
            >>> from modules.vault import Vault
            >>> vault = Vault()
            >>> db = Database(vault=vault)
        """
        self.json = json
        self.vault = vault
        self.db_role = db_role
        self.error = psycopg2.Error
        self.database_connections = self.create_connection_pool()

        self._prepare_db()
        self._migrations()
        self._reset_stale_records()

    def create_connection_pool(self) -> pool.SimpleConnectionPool:
        """
        Create a connection pool for the PostgreSQL database.

        Returns:
            pool.SimpleConnectionPool: A connection pool for the PostgreSQL database.
        """
        required_keys_configuration = {"host", "port", "dbname", "connections"}
        required_keys_credentials = {"username", "password"}
        db_configuration = self.vault.kv2engine.read_secret(path='configuration/database')
        db_credentials = self.vault.dbengine.generate_credentials(role=self.db_role)

        if not db_configuration or not db_credentials:
            raise ValueError('Database configuration or credentials are missing')

        missing_keys = (required_keys_configuration - set(db_configuration.keys())) | (required_keys_credentials - set(db_credentials.keys()))
        if missing_keys:
            raise KeyError("Missing keys in the database configuration or credentials: {missing_keys}")

        log.info(
            '[Database]: Creating a connection pool for the %s:%s/%s',
            db_configuration['host'], db_configuration['port'], db_configuration['dbname']
        )
        settings = {
            'minconn': 1, 'maxconn': db_configuration['connections'], 'host': db_configuration['host'], 'port': db_configuration['port'],
            'user': db_credentials['username'], 'password': db_credentials['password'], 'database': db_configuration['dbname']
        }
        return pool.SimpleConnectionPool(**settings)

    def get_connection(self) -> psycopg2.extensions.connection:
        """
        Get a connection from the connection pool.

        Returns:
            psycopg2.extensions.connection: A connection to the PostgreSQL database.
        """
        return self.database_connections.getconn()

    def close_connection(self, connection: psycopg2.extensions.connection) -> None:
        """
        Close the cursor and return it to the connection pool.

        Args:
            connection (psycopg2.extensions.connection): A connection to the PostgreSQL database.
        """
        self.database_connections.putconn(connection)

    def _prepare_db(self) -> None:
        """
        Prepare the database by creating and initializing the necessary tables.
        """
        # Read configuration file for database initialization
        configuration_path = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '../configs/databases.json'))
        with open(configuration_path, encoding='UTF-8') as config_file:
            database_init_configuration = json.load(config_file)

        # Create databases if does not exist
        for table in database_init_configuration.get('Tables', None):
            self._create_table(table_name=table['name'], columns="".join(f"{column}" for column in table['columns']))
            log.info('[Database]: Prepare Database: create table `%s` (if does not exist)', table['name'])

        # Write necessary data to the database (service records)
        if database_init_configuration.get('DataSeeding', None):
            # ! This code block needs to be improved after some service data will appear for filling,
            # ! because this code creates duplicate lines each time the project is started.
            for data in database_init_configuration['DataSeeding']:
                self._insert(table_name=data['table'], columns=tuple(data['data'].keys()), values=tuple(data['data'].values()))
                log.info('[Database]: Prepare Database: data seeding has been added to the `%s` table', data['table'])

    def _migrations(self) -> None:
        """
        Execute database migrations to update the database schema or data.
        """
        log.info('[Database]: Migrations: Preparing to execute database migrations...')
        # Migrations directory
        migrations_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '../migrations'))
        sys.path.append(migrations_dir)
        migration_files = [f for f in os.listdir(migrations_dir) if f.endswith('.py')]
        migration_files.sort()

        for migration_file in migration_files:
            if migration_file.endswith('.py'):
                migration_module_name = migration_file[:-3]

                if not self._is_migration_executed(migration_name=migration_module_name):
                    log.info('[Database]: Migrations: executing the %s migration...', migration_module_name)
                    migration_module = importlib.import_module(name=migration_module_name)
                    migration_module.execute(self)
                    version = getattr(migration_module, 'VERSION', migration_module_name)
                    self._mark_migration_as_executed(migration_name=migration_module_name, version=version)
                else:
                    log.info('[Database] Migrations: the %s has already been executed and was skipped', migration_module_name)
            else:
                log.error('[Database]: Migrations: the %s is not a valid migration file', migration_file)

    def _is_migration_executed(self, migration_name: str = None) -> bool:
        """
        Check if a migration has already been executed.

        Args:
            migration_name (str): The name of the migration to check.

        Returns:
            bool: True if the migration has been executed, False otherwise.
        """
        return self._select(table_name='migrations', columns=('id',), condition=f"name = '{migration_name}'")

    def _mark_migration_as_executed(self, migration_name: str = None, version: str = None) -> None:
        """
        Inserts a migration into the migrations table to mark it as executed.

        Args:
            migration_name (str): The name of the migration to mark as executed.
        """
        self._insert(table_name='migrations', columns=('name', 'version'), values=(migration_name, version))

    def _create_table(self, table_name: str = None, columns: str = None) -> None:
        """
        Create a new table in the database with the given name and columns if it does not already exist.

        Args:
            table_name (str): The name of the table to create.
            columns (str): A string containing the column definitions for the table.

        Examples:
            To create a new table called 'users' with columns 'id' and 'name', you can call the method like this:
            >>> _create_table('users', 'id INTEGER PRIMARY KEY, name TEXT')
        """
        conn = self.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(f"CREATE TABLE IF NOT EXISTS {table_name} ({columns})")
        conn.commit()
        self.close_connection(conn)

    @reconnect_on_exception
    def _insert(self, table_name: str = None, columns: tuple = None, values: tuple = None) -> None:
        """
        Inserts a new row into the specified table with the given columns and values.

        Args:
            table_name (str): The name of the table to insert the row into.
            columns (tuple): A tuple containing the names of the columns to insert the values into.
            values (tuple): A tuple containing the values to insert into the table.

        Examples:
            >>> db_client._insert(
            ...   table_name='users',
            ...   columns=('username', 'email'),
            ...   values=('john_doe', 'john_doe@example.com')
            ... )
        """
        try:
            sql_query = f"INSERT INTO {table_name} ({', '.join(columns)}) VALUES ({', '.join(['%s'] * len(columns))})"
            conn = self.get_connection()
            with conn.cursor() as cursor:
                cursor.execute(sql_query, values)
            conn.commit()
            self.close_connection(conn)
        except IndexError as error:
            log.error(
                '[Database]: An error occurred while inserting a row into the table %s: %s\nColumns: %s\nValues: %s\nQuery: %s',
                table_name, error, columns, values, sql_query
            )
        except TypeError as error:
            log.error(
                '[Database]: Wrong data type in the columns or values: %s\nColumns: %s\nValues: %s\nQuery: %s',
                error, columns, values, sql_query
            )
        except psycopg2.Error as error:
            log.error(
                '[Database]: A database-related error occurred: %s\nColumns: %s\nValues: %s\nQuery: %s',
                error, columns, values, sql_query
            )

    @reconnect_on_exception
    def _select(self, table_name: str = None, columns: tuple = None, **kwargs) -> list | None:
        """
        Selects rows from the specified table with the given columns based on the specified condition.

        Args:
            table_name (str): The name of the table to select data from.
            columns (tuple): A tuple containing the names of the columns to select.

        Keyword Args:
            condition (str): The condition to use to select the data.
            order_by (str): The column to use for ordering the data.
            limit (int): The maximum number of rows to return.

        Returns:
            list: a list of tuples containing the selected data.
                or
            None: if no data is found.

        Examples:
            >>> _select(table_name='users', columns=('username', 'email'), condition="id=1")
            [('john_doe', 'john_doe@exmaple.com')]
        """
        # base query
        sql_query = f"SELECT {', '.join(columns)} FROM {table_name}"

        if kwargs.get('condition', None):
            sql_query += f" WHERE {kwargs.get('condition')}"
        if kwargs.get('order_by', None):
            sql_query += f" ORDER BY {kwargs.get('order_by')}"
        if kwargs.get('limit', None):
            sql_query += f" LIMIT {kwargs.get('limit')}"
        if kwargs.get('offset', None) is not None:
            sql_query += f" OFFSET {kwargs.get('offset')}"

        conn = self.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(sql_query)
            response = cursor.fetchall()
        self.close_connection(conn)
        return response if response else None

    @reconnect_on_exception
    def _count(self, table_name: str = None, condition: str = None) -> int:
        """
        Count the number of rows in a table based on a condition.

        Args:
            table_name (str): The name of the table to count rows from.
            condition (str): The condition to use for counting rows.

        Returns:
            int: The number of rows that match the condition.

        Examples:
            >>> _count(table_name='users', condition="username='john_doe'")
            1
        """
        conn = self.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(f"SELECT COUNT(*) FROM {table_name} WHERE {condition}")
            count = cursor.fetchone()[0]
        self.close_connection(conn)
        return count

    @reconnect_on_exception
    def _update(self, table_name: str = None, values: str = None, condition: str = None) -> None:
        """
        Update the specified table with the given values of values based on the specified condition.

        Args:
            table_name (str): The name of the table to update.
            values (str): The values of values to update in the table.
            condition (str): The condition to use for updating the table.

        Examples:
            >>> _update('users', "username='new_username', password='new_password'", "id=1")
        """
        conn = self.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(f"UPDATE {table_name} SET {values} WHERE {condition}")
        conn.commit()
        self.close_connection(conn)

    @reconnect_on_exception
    def _delete(self, table_name: str = None, condition: str = None) -> None:
        """
        Delete rows from a table based on a condition.

        Args:
            table_name (str): The name of the table to delete rows from.
            condition (str): The condition to use to determine which rows to delete.

        Examples:
            To delete all rows from the 'users' table where the 'username' column is 'john':
            >>> db._delete('users', "username='john'")
        """
        conn = self.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(f"DELETE FROM {table_name} WHERE {condition}")
        conn.commit()
        self.close_connection(conn)

    def _reset_stale_records(self) -> None:
        """
        Reset stale records in the database. To ensure that the bot is restored after a restart.
        More: https://github.com/obervinov/pyinstabot-downloader/issues/84
        """
        # Reset stale status_message (can be only one status_message per chat)
        log.info('[Database]: Resetting stale status messages...')
        status_messages = self._select(table_name='messages', columns=("id", "state"), condition="message_type = 'status_message'")
        if status_messages:
            for message in status_messages:
                if message[1] != 'updated':
                    self._update(table_name='messages', values="state = 'updated'", condition=f"id = '{message[0]}'")
                    log.info('[Database]: Stale status messages have been reset')
                else:
                    log.info('[Database]: No stale status messages found')

        # Raw content items left in 'processing' by a process that died mid-batch: nothing in this
        # freshly started process is working on them, so they go back to the queue.
        try:
            reset_ids = self.reset_stuck_raw_content_items()
            if reset_ids:
                log.warning('[Database]: Reset %d raw content item(s) stuck in processing: %s', len(reset_ids), reset_ids)
        except Exception as error:  # pylint: disable=broad-exception-caught
            log.error('[Database]: Failed to reset stuck raw content items: %s', str(error))

    @staticmethod
    def create_queue_message_data(
        user_id: str,
        post_id: str,
        post_url: str,
        link_type: str,
        message_id: str,
        chat_id: str,
        scheduled_time: datetime | str = None,
        post_owner: str = 'undefined',
        download_status: str = 'not started',
        upload_status: str = 'not started'
    ) -> dict:
        """
        Create a standardized data dictionary for adding a message to the queue.
        This ensures consistency between bot.py and webui.py when adding posts to the queue.

        Args:
            user_id (str): The user ID of the message sender.
            post_id (str): The ID of the post (shortcode for posts, username for profiles).
            post_url (str): The URL of the post.
            link_type (str): The type of link ('post', 'profile', 'account').
            message_id (str): The message ID (Telegram message ID or webui_{post_id}).
            chat_id (str): The chat ID.
            scheduled_time (datetime | str, optional): Scheduled time for processing. Defaults to now.
            post_owner (str, optional): The username of the post owner. Defaults to 'undefined'.
            download_status (str, optional): Download status. Defaults to 'not started'.
            upload_status (str, optional): Upload status. Defaults to 'not started'.

        Returns:
            dict: A standardized data dictionary for queue message insertion.

        Examples:
            >>> data = DatabaseClient.create_queue_message_data(
            ...     user_id='123456',
            ...     post_id='ABC123xyz',
            ...     post_url='https://www.instagram.com/p/ABC123xyz/',
            ...     link_type='post',
            ...     message_id='12345',
            ...     chat_id='123456'
            ... )
            >>> database.add_message_to_queue(data)
        """
        if scheduled_time is None:
            scheduled_time = datetime.now()

        # Convert datetime to string if needed
        if isinstance(scheduled_time, datetime):
            scheduled_time = scheduled_time.strftime('%Y-%m-%d %H:%M:%S')

        return {
            'user_id': user_id,
            'post_id': post_id,
            'post_url': post_url.split('?')[0],
            'post_owner': post_owner,
            'link_type': link_type,
            'message_id': message_id,
            'chat_id': chat_id,
            'scheduled_time': scheduled_time,
            'download_status': download_status,
            'upload_status': upload_status
        }

    def add_message_to_queue(self, data: dict = None) -> str:
        """
        Add a message to the queue table in the database.

        Args:
            data (dict): A dictionary containing the message details.

        Parameters:
            user_id (str): The user ID of the message sender.
            post_id (str): The ID of the post the message is related to.
            post_url (str): The URL of the post the message is related to.
            post_owner (str): The username of the post owner.
            link_type (str): The type of link in the message.
            message_id (str): The ID of the message.
            chat_id (str): The ID of the chat the message belongs to.
            scheduled_time (str): The time the message is scheduled to be sent.
            download_status (str): The status of the post downloading process.
            upload_status (str): The status of the post uploading process.

        Returns:
            str: A message indicating that the message was added to the queue.

        Examples:
            >>> data = {
            ...     'user_id': '12345',
            ...     'post_id': '67890',
            ...     'post_url': 'https://www.example.com/p/67890/',
            ...     'post_owner': 'johndoe',
            ...     'link_type': 'profile',
            ...     'message_id': 'abcde',
            ...     'chat_id': 'xyz',
            ...     'scheduled_time': '2022-01-01 12:00:00',
            ...     'download_status': 'not started',
            ...     'upload_status': 'not started'
            ... }
            >>> database.add_message_to_queue(data=data)
            'abcde: added to queue'
        """
        self._insert(
            table_name='queue',
            columns=(
                "user_id", "post_id", "post_url", "post_owner", "link_type",
                "message_id", "chat_id", "scheduled_time", "download_status", "upload_status"
            ),
            values=(
                data.get('user_id', None), data.get('post_id', None), data.get('post_url', None), data.get('post_owner', None),
                data.get('link_type', None), data.get('message_id', None), data.get('chat_id', None), data.get('scheduled_time', None),
                data.get('download_status', 'not started'), data.get('upload_status', 'not started')
            )
        )
        return f"{data.get('message_id', None)}: added to queue"

    def get_message_from_queue(self, scheduled_time: str = None) -> tuple:
        """
        Get a one message from the queue table that is scheduled to be sent at the specified time.
        The message will be returned before or equal to the specified timestamp in the argument.

        Args:
            scheduled_time (str): The time at which the message is scheduled to be sent.

        Returns:
            tuple: A tuple containing the message from the queue.
            (id, user_id, post_id, post_url, post_owner, link_type, message_id, chat_id, scheduled_time, download_status, upload_status, timestamp, state)

        Examples:
            >>> database.get_message_from_queue('2022-01-01 12:00:00')
            (1, '123456789', 'vahj5AN8aek', 'https://www.example.com/p/vahj5AN8aek', 'johndoe', 'post', '12345', '12346', '123456789',
            datetime.datetime(2023, 11, 14, 21, 21, 22, 603440), 'None', 'None', datetime.datetime(2023, 11, 14, 21, 14, 26, 680024), 'waiting')
        """
        message = self._select(
            table_name='queue', columns=("*"), condition=f"scheduled_time <= '{scheduled_time}' AND state IN ('waiting', 'processing')", limit=1
        )
        return message[0] if message else None

    def update_message_state_in_queue(self, post_id: str = None, state: str = None, **kwargs) -> str:
        """
        Update the state of a message in the queue table and move it to the processed table if the state is 'processed'.

        Args:
            post_id (str): The ID of the post.
            state (str): The new state of the message.

        Keyword Arguments:
            download_status (str): The status of the post downloading process.
            upload_status (str): The status of the post uploading process.
            post_owner (str): The ID of the post owner.

        Parameters:
            table_name (str): The name of the table to update.
            values (str): The new value for the state column.
            condition (str): The condition to use to select the row to update.

        Returns:
            str: A response message indicating the status of the update.

        Examples:
            >>> database.update_message_state_in_queue(
                    post_id='123',
                    state='processed',
                    download_status='completed',
                    upload_status='completed',
                    post_owner='username123'
                )
            '456: processed'
        """
        values = f"state = '{state}'"

        if kwargs.get('post_owner'):
            values += f", post_owner = '{kwargs.get('post_owner')}'"
        if kwargs.get('download_status'):
            values += f", download_status = '{kwargs.get('download_status')}'"
        if kwargs.get('upload_status'):
            values += f", upload_status = '{kwargs.get('upload_status')}'"

        self._update(table_name='queue', values=values, condition=f"post_id = '{post_id}'")

        if state == 'processed':
            processed_message = self._select(table_name='queue', columns=("*"), condition=f"post_id = '{post_id}'", limit=1)
            self._insert(
                table_name='processed',
                columns=(
                    "user_id", "post_id", "post_url", "post_owner", "link_type", "message_id", "chat_id", "download_status", "upload_status", "state"
                ),
                values=(
                    processed_message[0][1], processed_message[0][2], processed_message[0][3], processed_message[0][4],
                    processed_message[0][5], processed_message[0][6], processed_message[0][7],
                    kwargs.get('download_status', 'pending'), kwargs.get('upload_status', 'pending'), state
                )
            )
            self._delete(table_name='queue', condition=f"post_id = '{post_id}'")
            response = f"{processed_message[0][6]}: processed"
        else:
            response = f"{post_id}: state updated"

        return response

    def update_schedule_time_in_queue(self, post_id: str = None, user_id: str = None, scheduled_time: str = None) -> str:
        """
        Update the scheduled time of a message in the queue table.

        Args:
            post_id (str): The ID of the post.
            user_id (str): The ID of the user.
            scheduled_time (str): The new scheduled time for the message.

        Returns:
            str: A response message indicating the status of the update.

        Examples:
            >>> update_schedule_time_in_queue(post_id='123', user_id='12345', scheduled_time='2022-01-01 12:00:00')
            '123: scheduled time updated'
        """
        self._update(table_name='queue', values=f"scheduled_time = '{scheduled_time}'", condition=f"post_id = '{post_id}' AND user_id = '{user_id}'")
        return f"{post_id}: scheduled time updated"

    def get_user_queue(self, user_id: str = None, limit: int = 3) -> dict:
        """
        Get messages from the queue table for the specified user.
        Returns the last 3 messages and total number of messages in the queue table for the user.

        Args:
            user_id (str): The ID of the user.
            limit (int): The maximum number of messages to retrieve.

        Returns:
            dict: A dictionary containing the total number of messages and a list of the messages from the queue table for the specified user.

        Examples:
            >>> get_user_queue(user_id='12345')
            {'counter': 1, 'messages': [
                {
                    'post_id': '123456789',
                    'scheduled_time': '2022-01-01 12:00:00',
                    'state': 'waiting',
                    'download_status': 'not started',
                    'upload_status': 'not started'
                }
            ]}
        """
        result = []
        messages_list = self._select(
            table_name='queue',
            columns=("post_id", "scheduled_time", "state", "download_status", "upload_status"),
            condition=f"user_id = '{user_id}'",
            order_by='scheduled_time ASC',
            limit=limit
        )
        messages_count = self._count(table_name='queue', condition=f"user_id = '{user_id}'")
        if messages_list:
            for message in messages_list:
                result.append({
                    'post_id': message[0],
                    'scheduled_time': message[1],
                    'state': message[2],
                    'download_status': message[3],
                    'upload_status': message[4]
                })
        return {'counter': messages_count, 'messages': result}

    def get_user_processed(self, user_id: str = None, limit: int = 3) -> dict:
        """
        Get data from the processed table for the specified user.
        It returns the last 3 messages and total number of messages in the processed table for the user.
        It is used to display the last messages sent by the bot to the user.

        Args:
            user_id (str): The ID of the user.
            limit (int): The maximum number of messages to retrieve.

        Returns:
            dict: A dictionary containing the total number of messages and a list of the last five messages sent to the user.

        Examples:
            >>> get_user_processed(user_id='12345')
            {'counter': 1, 'messages': [{'post_id': '123456789', 'timestamp': '2022-01-01 12:00:00', 'state': 'processed'}]}
        """
        result = []
        messages_list = self._select(
            table_name='processed', columns=("post_id", "timestamp", "state"),
            condition=f"user_id = '{user_id}'", order_by='timestamp DESC', limit=limit
        )
        messages_count = self._count(table_name='processed', condition=f"user_id = '{user_id}'")
        if messages_list:
            for message in messages_list:
                result.append({'post_id': message[0], 'timestamp': message[1], 'state': message[2]})
        return {'counter': messages_count, 'messages': result}

    def get_accounts(self, limit: int = 20, offset: int = 0, sort_by: str = 'last_updated', sort_order: str = 'desc') -> dict:
        """
        Get accounts data from the accounts table with pagination.
        Returns account metadata including username, pk, full_name, counters, cursor, and last_updated.

        Args:
            limit (int): The maximum number of accounts to retrieve (default: 20).
            offset (int): The number of accounts to skip (default: 0).

        Returns:
            dict: A dictionary containing the total count and list of accounts with their metadata.

        Examples:
            >>> get_accounts(limit=10, offset=0)
            {'counter': 42, 'accounts': [{'username': 'example', 'pk': 123456, ...}]}
        """
        result = []

        sort_field_map = {
            'posts': 'media_count',
            'posts_downloaded': 'posts_downloaded',
            'followers': 'follower_count',
            'following': 'following_count',
            'last_updated': 'last_updated'
        }

        # Validate sort column and order to prevent SQL injection
        sort_field = sort_field_map.get(sort_by, 'last_updated')
        sort_direction = 'DESC' if str(sort_order).lower() == 'desc' else 'ASC'

        # For posts_downloaded, we need to fetch all and sort in Python since it's calculated
        if sort_field == 'posts_downloaded':
            # Fetch all accounts without limit/offset for in-memory sorting
            accounts_list = self._select(
                table_name='accounts',
                columns=('username', 'pk', 'full_name', 'media_count', 'follower_count', 'following_count', 'last_updated')
            )
        else:
            order_by = f"{sort_field} {sort_direction}"
            accounts_list = self._select(
                table_name='accounts',
                columns=('username', 'pk', 'full_name', 'media_count', 'follower_count', 'following_count', 'last_updated'),
                order_by=order_by,
                limit=limit,
                offset=offset
            )

        accounts_count = self._count(table_name='accounts', condition='TRUE')

        if accounts_list:
            for account in accounts_list:
                # Count downloaded posts for this account owner
                downloaded_count_result = self._select(
                    table_name='processed',
                    columns=('COUNT(*)',),
                    condition=f"post_owner = '{account[0]}'"
                )
                posts_downloaded = downloaded_count_result[0][0] if downloaded_count_result else 0

                result.append({
                    'username': account[0],
                    'pk': account[1],
                    'full_name': account[2],
                    'media_count': account[3],
                    'follower_count': account[4],
                    'following_count': account[5],
                    'last_updated': account[6],
                    'posts_downloaded': posts_downloaded
                })

        # Sort by posts_downloaded in Python if needed
        if sort_field == 'posts_downloaded':
            result.sort(key=lambda x: x['posts_downloaded'], reverse=(sort_direction == 'DESC'))
            # Apply pagination after sorting
            result = result[offset:offset + limit]

        return {'counter': accounts_count, 'accounts': result}

    def get_user_processed_stats(self, user_id: str = None) -> dict:
        """
        Get statistics about processed posts for a user, grouped by post owner.
        Calculates the count of posts processed from each owner.

        Args:
            user_id (str): The ID of the user.

        Returns:
            dict: A dictionary containing labels (owner names) and counts.
                  Returns empty dict if no processed items with owners exist.

        Examples:
            >>> get_user_processed_stats(user_id='12345')
            {'labels': ['owner1', 'owner2'], 'counts': [5, 3]}
        """
        all_processed = self._select(
            table_name='processed',
            columns=('post_owner',),
            condition=f"user_id = '{user_id}' AND post_owner IS NOT NULL AND post_owner != ''"
        )

        if not all_processed:
            return {'labels': [], 'counts': []}

        # Count occurrences of each owner
        owner_counts = {}
        for row in all_processed:
            owner = row[0]
            owner_counts[owner] = owner_counts.get(owner, 0) + 1

        # Sort by count descending and limit to top 25
        sorted_owners = sorted(owner_counts.items(), key=lambda x: x[1], reverse=True)[:25]

        return {
            'labels': [owner for owner, _ in sorted_owners],
            'counts': [count for _, count in sorted_owners]
        }

    def upsert_raw_content_scan_items(self, user_id: str, items: list[dict], scan_id: str) -> dict:
        """
        Insert or update scanned raw content candidates for a user.

        Args:
            user_id: User identifier.
            items: List of dict items with keys: item_name, item_path, mode.
            scan_id: Unique scan identifier.

        Returns:
            Dict with upsert counters.
        """
        inserted = 0
        updated = 0

        if not items:
            return {'inserted': 0, 'updated': 0}

        conn = self.get_connection()
        with conn.cursor() as cursor:
            for item in items:
                cursor.execute(
                    """
                    INSERT INTO raw_content_queue
                        (user_id, item_name, item_path, mode, post_id, post_url, post_owner, source, status, scan_id, content_files, scanned_at, updated_at)
                    VALUES
                        (%s, %s, %s, %s, %s, %s, %s, %s, 'scanned', %s, %s, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                    ON CONFLICT (user_id, item_path)
                    DO UPDATE SET
                        item_name = EXCLUDED.item_name,
                        mode = EXCLUDED.mode,
                        post_id = COALESCE(EXCLUDED.post_id, raw_content_queue.post_id),
                        post_url = COALESCE(EXCLUDED.post_url, raw_content_queue.post_url),
                        post_owner = COALESCE(EXCLUDED.post_owner, raw_content_queue.post_owner),
                        source = COALESCE(EXCLUDED.source, raw_content_queue.source),
                        status = CASE
                            WHEN raw_content_queue.status IN ('processing', 'completed') THEN raw_content_queue.status
                            ELSE 'scanned'
                        END,
                        scan_id = EXCLUDED.scan_id,
                        content_files = EXCLUDED.content_files,
                        scanned_at = CURRENT_TIMESTAMP,
                        updated_at = CURRENT_TIMESTAMP,
                        error_message = NULL
                    RETURNING (xmax = 0) AS inserted_row
                    """,
                    (
                        user_id,
                        item.get('item_name'),
                        item.get('item_path'),
                        item.get('mode', 'single'),
                        item.get('post_id'),
                        item.get('post_url'),
                        item.get('post_owner'),
                        item.get('source', 'instagram'),
                        scan_id,
                        item.get('content_files_json', '[]')
                    )
                )
                row = cursor.fetchone()
                if row and row[0]:
                    inserted += 1
                else:
                    updated += 1

        conn.commit()
        self.close_connection(conn)
        return {'inserted': inserted, 'updated': updated}

    def get_user_raw_content_items(
        self,
        user_id: str,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0
    ) -> list[dict]:
        """
        Fetch raw content queue items for user.
        """
        condition = f"user_id = '{user_id}'"
        if status:
            condition += f" AND status = '{status}'"

        rows = self._select(
            table_name='raw_content_queue',
            columns=(
                'id', 'item_name', 'item_path', 'mode', 'post_id',
                'post_url', 'post_owner', 'source', 'status', 'scan_id',
                'destination', 'files_moved', 'error_message',
                'scanned_at', 'started_at', 'finished_at', 'updated_at', 'content_files'
            ),
            condition=condition,
            order_by='id ASC',
            limit=limit,
            offset=offset
        )

        result = []
        if rows:
            for row in rows:
                result.append({
                    'id': row[0],
                    'item_name': row[1],
                    'item_path': row[2],
                    'mode': row[3],
                    'post_id': row[4],
                    'post_url': row[5],
                    'post_owner': row[6],
                    'source': row[7],
                    'status': row[8],
                    'scan_id': row[9],
                    'destination': row[10],
                    'files_moved': row[11],
                    'error_message': row[12],
                    'scanned_at': row[13],
                    'started_at': row[14],
                    'finished_at': row[15],
                    'updated_at': row[16],
                    'content_files': row[17]
                })
        return result

    def get_raw_content_items_by_ids(self, user_id: str, item_ids: list[int]) -> list[dict]:
        """
        Fetch raw content queue items by specific IDs for a user.
        Used for bulk processing of selected items.

        Args:
            user_id: User ID to filter by
            item_ids: List of item IDs to fetch

        Returns:
            List of item dicts
        """
        if not item_ids:
            return []

        conn = self.get_connection()
        with conn.cursor() as cursor:
            # Use parameterized query with IN clause
            placeholders = ','.join(['%s'] * len(item_ids))
            cursor.execute(
                f"""
                SELECT
                    id, item_name, item_path, mode, post_id,
                    post_url, post_owner, source, status, scan_id,
                    destination, files_moved, error_message,
                    scanned_at, started_at, finished_at, updated_at, content_files
                FROM raw_content_queue
                WHERE user_id = %s AND id IN ({placeholders})
                ORDER BY id ASC
                """,
                [user_id] + item_ids
            )
            rows = cursor.fetchall()
        self.close_connection(conn)

        result = []
        if rows:
            for row in rows:
                result.append({
                    'id': row[0],
                    'item_name': row[1],
                    'item_path': row[2],
                    'mode': row[3],
                    'post_id': row[4],
                    'post_url': row[5],
                    'post_owner': row[6],
                    'source': row[7],
                    'status': row[8],
                    'scan_id': row[9],
                    'destination': row[10],
                    'files_moved': row[11],
                    'error_message': row[12],
                    'scanned_at': row[13],
                    'started_at': row[14],
                    'finished_at': row[15],
                    'updated_at': row[16],
                    'content_files': row[17]
                })
        return result

    def update_raw_content_item_status(
        self,
        item_id: int,
        status: str,
        destination: str | None = None,
        files_moved: int | None = None,
        error_message: str | None = None
    ) -> None:
        """
        Update raw content queue item processing state.
        """
        conn = self.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE raw_content_queue
                SET
                    status = %s,
                    destination = COALESCE(%s, destination),
                    files_moved = COALESCE(%s, files_moved),
                    error_message = %s,
                    started_at = CASE
                        WHEN %s = 'processing' AND started_at IS NULL THEN CURRENT_TIMESTAMP
                        ELSE started_at
                    END,
                    finished_at = CASE
                        WHEN %s IN ('completed', 'error') THEN CURRENT_TIMESTAMP
                        ELSE finished_at
                    END,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                """,
                (status, destination, files_moved, error_message, status, status, item_id)
            )
        conn.commit()
        self.close_connection(conn)

    def update_raw_content_item_fields(self, item_id: int, user_id: str, fields: dict) -> bool:
        """
        Manually update editable metadata fields of a queue item.

        Lets an operator fix values the app could not extract (e.g. a missing owner or post_id)
        without re-scanning - processing reads these values directly from the queue. Only
        whitelisted columns are written and the update is scoped to the owning user.

        Args:
            item_id: Queue row id.
            user_id: Owning user (rows of other users are never touched).
            fields: Candidate field->value map; keys outside the whitelist are ignored.

        Returns:
            True if a row was updated, False if nothing valid was provided or no row matched.
        """
        allowed = ('post_owner', 'post_id', 'post_url', 'source')
        updates = {k: (v.strip() if isinstance(v, str) else v) for k, v in (fields or {}).items() if k in allowed}
        if not updates:
            return False

        set_clause = ", ".join(f"{col} = %s" for col in updates)
        params = list(updates.values()) + [item_id, user_id]

        conn = self.get_connection()
        updated = 0
        with conn.cursor() as cursor:
            cursor.execute(
                f"UPDATE raw_content_queue SET {set_clause}, updated_at = CURRENT_TIMESTAMP "
                "WHERE id = %s AND user_id = %s",
                params
            )
            updated = cursor.rowcount
        conn.commit()
        self.close_connection(conn)
        return updated > 0

    def get_user_raw_content_stats(self, user_id: str) -> dict:
        """
        Return status counters for raw content queue items.
        """
        conn = self.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT status, COUNT(*)
                FROM raw_content_queue
                WHERE user_id = %s
                GROUP BY status
                """,
                (user_id,)
            )
            rows = cursor.fetchall()
        self.close_connection(conn)

        stats = {
            'total': 0,
            'scanned': 0,
            'processing': 0,
            'completed': 0,
            'error': 0
        }

        if rows:
            for status, count in rows:
                stats['total'] += count
                if status in stats:
                    stats[status] = count

        return stats

    def count_raw_content_items(self, user_id: str, status: str | None = None) -> int:
        """
        Count raw content queue items for a user with optional status filter.
        Uses parameterized queries to prevent SQL injection.

        Args:
            user_id: User ID to count items for
            status: Optional status filter ('scanned', 'processing', 'completed', 'error')

        Returns:
            Count of matching items
        """
        conn = self.get_connection()
        with conn.cursor() as cursor:
            if status:
                cursor.execute(
                    "SELECT COUNT(*) FROM raw_content_queue WHERE user_id = %s AND status = %s",
                    (user_id, status)
                )
            else:
                cursor.execute(
                    "SELECT COUNT(*) FROM raw_content_queue WHERE user_id = %s",
                    (user_id,)
                )
            count = cursor.fetchone()[0]
        self.close_connection(conn)
        return count

    def clear_raw_content_scanned_items(self, user_id: str, clear_all: bool = False) -> int:
        """
        Delete scanned items before a new scan.

        Args:
            user_id: User ID to clear items for
            clear_all: If True, delete ALL items including completed/error.
                      If False, only delete scanned/processing items.
        """
        conn = self.get_connection()
        with conn.cursor() as cursor:
            if clear_all:
                cursor.execute(
                    """
                    DELETE FROM raw_content_queue
                    WHERE user_id = %s
                    """,
                    (user_id,)
                )
            else:
                cursor.execute(
                    """
                    DELETE FROM raw_content_queue
                    WHERE user_id = %s AND status IN ('scanned', 'processing')
                    """,
                    (user_id,)
                )
            deleted = cursor.rowcount
        conn.commit()
        self.close_connection(conn)
        return deleted

    def reset_raw_content_items_to_scanned(self, user_id: str, item_paths: list[str]) -> int:
        """
        Put completed raw content items back into the queue so they can be processed again.

        Args:
            user_id: User ID owning the items
            item_paths: item_path values to reset

        Returns:
            Number of rows reset
        """
        if not item_paths:
            return 0
        conn = self.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE raw_content_queue
                SET status = 'scanned', error_message = NULL, finished_at = NULL,
                    files_moved = 0, updated_at = CURRENT_TIMESTAMP
                WHERE user_id = %s AND item_path = ANY(%s) AND status = 'completed'
                """,
                (user_id, list(item_paths))
            )
            count = cursor.rowcount
        conn.commit()
        self.close_connection(conn)
        return count

    def reset_stuck_raw_content_items(self, user_id: str | None = None, exclude_ids: set | None = None) -> list[int]:
        """
        Put items stuck in 'processing' back to 'scanned'.

        An item is stuck when the process that marked it 'processing' died before writing a terminal
        status (OOM kill, pod restart): nothing will ever finish it, and the WebUI keeps the table
        locked while any item is 'processing'.

        Args:
            user_id: Limit to this user's items. None resets every user's items (startup).
            exclude_ids: Item ids a live batch in this process is still working on - left untouched.

        Returns:
            Ids of the rows that were reset.
        """
        conditions = ["status = 'processing'"]
        params: list = []
        if user_id is not None:
            conditions.append("user_id = %s")
            params.append(user_id)
        if exclude_ids:
            conditions.append("NOT (id = ANY(%s))")
            params.append(sorted(int(i) for i in exclude_ids))
        conn = self.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                f"""
                UPDATE raw_content_queue
                SET status = 'scanned', started_at = NULL, error_message = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE {' AND '.join(conditions)}
                RETURNING id
                """,
                tuple(params)
            )
            reset_ids = [row[0] for row in cursor.fetchall()]
        conn.commit()
        self.close_connection(conn)
        return reset_ids

    def get_completed_raw_content_paths(self, user_id: str) -> set:
        """
        Get all completed raw content item paths for a user.
        Used to exclude them from new scans.

        Args:
            user_id: User ID to get completed items for

        Returns:
            Set of completed item_path values
        """
        conn = self.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT item_path
                FROM raw_content_queue
                WHERE user_id = %s AND status = 'completed'
                """,
                (user_id,)
            )
            rows = cursor.fetchall()
        self.close_connection(conn)

        completed_paths = set()
        if rows:
            for row in rows:
                completed_paths.add(row[0])
        return completed_paths

    def get_user_config(self, user_id: str, component: str) -> dict:
        """
        Get configuration for a user and specific component from app_config table.

        Args:
            user_id: User ID
            component: Component name (e.g., 'raw_processing', 'downloader', 'uploader')

        Returns:
            Dict with component configuration, empty dict if not configured
        """
        conn = self.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT config, updated_at
                FROM app_config
                WHERE user_id = %s AND component = %s
                """,
                (user_id, component)
            )
            row = cursor.fetchone()
        self.close_connection(conn)

        if row:
            config = row[0] if isinstance(row[0], dict) else {}
            return {
                'config': config,
                'updated_at': row[1].isoformat() if row[1] else None
            }
        return {}

    def set_user_config(self, user_id: str, component: str, config: dict) -> str:
        """
        Set or update configuration for a user and specific component in app_config table.
        Config is stored as JSONB and can contain any structure.

        Args:
            user_id: User ID
            component: Component name (e.g., 'raw_processing', 'downloader', 'uploader')
            config: Dict with configuration parameters

        Returns:
            Status message
        """
        import json
        conn = self.get_connection()
        with conn.cursor() as cursor:
            config_json = json.dumps(config) if config else '{}'
            cursor.execute(
                """
                INSERT INTO app_config (user_id, component, config, updated_at)
                VALUES (%s, %s, %s::jsonb, CURRENT_TIMESTAMP)
                ON CONFLICT (user_id, component) DO UPDATE SET
                    config = %s::jsonb,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (user_id, component, config_json, config_json)
            )
        conn.commit()
        self.close_connection(conn)
        return f"Config for {component} updated for user {user_id}"

    def add_raw_item_to_processed(
        self,
        user_id: str,
        item_id: int,
        item_path: str,
        source: str,
        post_id: str,
        destination: str | None = None
    ) -> str:
        """
        Add a successfully processed raw-content item to the unified processed table.

        Notes:
            - Uses link_type = 'raw_<source>' to separate raw ingestion from API queue flow.
            - Skips insert if the same user_id + post_id + link_type already exists.
        """
        link_type = f"raw_{source}"
        post_owner = 'unknown'
        post_url = item_path

        # Prefer enriched data from raw_content_queue if present
        try:
            raw_item = self._select(
                table_name='raw_content_queue',
                columns=('post_url', 'post_owner'),
                condition=f"id = {item_id}",
                limit=1
            )
            if raw_item:
                if raw_item[0][0]:
                    post_url = raw_item[0][0]
                if raw_item[0][1]:
                    post_owner = raw_item[0][1]
        except (TypeError, ValueError, IndexError):
            pass

        if destination and post_owner == 'unknown':
            try:
                post_owner = destination.rstrip('/').split('/')[-1] or 'unknown'
            except (AttributeError, TypeError, ValueError):
                post_owner = 'unknown'

        existing = self._select(
            table_name='processed',
            columns=('id',),
            condition=(
                f"user_id = '{user_id}' AND post_id = '{post_id}' "
                f"AND link_type = '{link_type}'"
            ),
            limit=1
        )
        if existing:
            return f"raw_{item_id}: already in processed"

        self._insert(
            table_name='processed',
            columns=(
                'user_id',
                'post_id',
                'post_url',
                'post_owner',
                'link_type',
                'message_id',
                'chat_id',
                'download_status',
                'upload_status',
                'state'
            ),
            values=(
                user_id,
                post_id,
                post_url,
                post_owner,
                link_type,
                f'raw_{item_id}',
                user_id,
                'completed',
                'completed',
                'processed'
            )
        )
        return f"raw_{item_id}: added to processed"

    def check_message_uniqueness(self, post_id: str = None, user_id: str = None) -> bool:
        """
        Check if a message with the given post ID and chat ID already exists in the queue.

        Args:
            post_id (str): The ID of the post.
            user_id (str): The ID of the chat.

        Returns:
            bool: True if the message is unique, False otherwise.

        Examples:
            >>> check_message_uniqueness(post_id='12345', user_id='67890')
            True
        """
        queue = self._select(table_name='queue', columns=("id",), condition=f"post_id = '{post_id}' AND user_id = '{user_id}'", limit=1)
        processed = self._select(table_name='processed', columns=("id",), condition=f"post_id = '{post_id}' AND user_id = '{user_id}'", limit=1)
        if queue or processed:
            return False
        return True

    def keep_message(self, message_id: str = None, chat_id: str = None, message_content: str | dict = None, **kwargs) -> str:
        """
        Add a message to the messages table in the database.
        It is used to store the last message sent to the user for updating the message in the future.

        Args:
            message_id (str): The ID of the message.
            chat_id (str): The ID of the chat.
            message_content (str | dict): The content of the message.

        Keyword Args:
            message_type (str): The type of the message.
            state (str): The state of the message.
            recreated (bool): A flag indicating whether the message was recreated.

        Returns:
            str: A message indicating that the message was added to the messages table.

        Examples:
            >>> keep_message('12345', '67890', 'Hello, World!', message_type='status_message', state='updated')
            '12345 kept' or '12345 updated'
        """
        message_type = kwargs.get('message_type', None)
        state = kwargs.get('state', 'updated')
        recreated = kwargs.get('recreated', False)
        message_content_hash = get_hash(message_content)
        check_exist_message_type = self._select(
            table_name='messages', columns=("id", "message_id"), condition=f"message_type = '{message_type}' AND chat_id = '{chat_id}'"
        )
        response = None

        if check_exist_message_type and recreated:
            self._update(
                table_name='messages',
                values=(
                    f"message_content_hash = '{message_content_hash}', message_id = '{message_id}', "
                    f"state = '{state}', updated_at = CURRENT_TIMESTAMP, created_at = CURRENT_TIMESTAMP"
                ),
                condition=f"id = '{check_exist_message_type[0][0]}'"
            )
            response = f"{message_id} recreated"

        elif check_exist_message_type and not recreated:
            self._update(
                table_name='messages',
                values=(
                    f"message_content_hash = '{message_content_hash}', message_id = '{message_id}', state = '{state}', updated_at = CURRENT_TIMESTAMP"
                ),
                condition=f"id = '{check_exist_message_type[0][0]}'"
            )
            response = f"{message_id} updated"

        elif not check_exist_message_type:
            self._insert(
                table_name='messages',
                columns=("message_id", "chat_id", "message_type", "message_content_hash", "producer"),
                values=(message_id, chat_id, message_type, message_content_hash, 'bot')
            )
            response = f"{message_id} kept"

        else:
            log.warning('[Database]: Message with ID %s already exists in the messages table and cannot be updated', message_id)
            response = f"{message_id} already exists"

        return response

    def update_message_state(self, message_type: str = None, chat_id: str = None, state: str = None) -> None:
        """
        Change only the state of a message in the messages table. The content hash stays as it was,
        so an update that has not reached Telegram is still seen as a difference and gets retried.

        Args:
            message_type (str): The type of the message.
            chat_id (str): The ID of the chat.
            state (str): The new state of the message.

        Examples:
            >>> update_message_state(message_type='status_message', chat_id='12345', state='updating')
        """
        self._update(
            table_name='messages',
            values=f"state = '{state}', updated_at = CURRENT_TIMESTAMP",
            condition=f"message_type = '{message_type}' AND chat_id = '{chat_id}'"
        )

    def get_users(self, only_allowed: bool = True) -> dict:
        """
        This method will be deprecated after https://github.com/obervinov/users-package/issues/44 (users-package:v3.1.0).
        Get a dictionary of all users with their metadata from the users table in the database.
        By default, the method returns only allowed users.

        Args:
            only_allowed (bool): A flag indicating whether to return only allowed users. Default is True.

        Returns:
            dict: A dictionary containing all users in the database and their metadata.

        Examples:
            >>> get_users()
            [{'user_id': '12345', 'chat_id': '67890', 'status': 'denied'}, {'user_id': '12346', 'chat_id': '67891', 'status': 'allowed'}]
        """
        users_dict = []
        if only_allowed:
            users = self._select(table_name='users', columns=("user_id", "chat_id", "status"), condition="status = 'allowed'", limit=1000)
        else:
            users = self._select(table_name='users', columns=("user_id", "chat_id", "status"), limit=1000)

        if users:
            for user in users:
                users_dict.append({'user_id': user[0], 'chat_id': user[1], 'status': user[2]})
        return users_dict

    def get_considered_message(self, message_type: str = None, chat_id: str = None) -> tuple:
        """
        Get a message with specified type and chat ID from the messages table in the database.

        Args:
            message_type (str): The type of the message.
            chat_id (str): The ID of the chat.

        Returns:
            tuple: A tuple containing the message from the messages table.

        Examples:
            >>> current_message_id(message_type='status_message', chat_id='12345')
            # ('message_id', 'chat_id', 'created_at', 'updated_at', 'message_content_hash', 'state')
            ('123456789', '12345', datetime.datetime, datetime.datetime, 'hash', 'updated')
        """
        message = self._select(
            table_name='messages',
            columns=("message_id", "chat_id", "created_at", "updated_at", "message_content_hash", "state"),
            condition=f"message_type = '{message_type}' AND chat_id = '{chat_id}'",
            limit=1
        )
        return message[0] if message else None

    def add_account_info(self, data: dict = None) -> None:
        """
        Add account information to the accounts table in the database.

        Args:
            data (dict): A dictionary containing the account details. Keep only the necessary keys.

        Parameters:
            username (str): The username of the account.
            pk (int): The primary key of the account.
            full_name (str): The full name of the account.
            media_count (int): The number of media items in the account.
            follower_count (int): The number of followers of the account.
            following_count (int): The number of accounts the account is following.
            cursor (str): The cursor for the account.
        """
        keys_to_keep = ['username', 'pk', 'full_name', 'media_count', 'follower_count', 'following_count', 'cursor']
        filtered_dict = {key: data[key] for key in keys_to_keep if key in data}
        exist_account = self._select(table_name='accounts', columns=("id",), condition=f"username = '{data.get('username')}'")

        if exist_account:
            self._update(
                table_name='accounts',
                values=", ".join(f"{key} = '{value}'" for key, value in filtered_dict.items()),
                condition=f"id = '{exist_account[0][0]}'"
            )
        else:
            self._insert(table_name='accounts', columns=tuple(filtered_dict.keys()), values=tuple(filtered_dict.values()))

    def get_account_info(self, username: str = None) -> tuple:
        """
        Get the account information from the accounts table in the database.

        Args:
            username (str): The username of the account.

        Returns:
            tuple: A tuple containing the account information from the accounts table.
                pk (int): The primary key of the account.
                cursor (str): The cursor for the account.
        """
        account = self._select(table_name='accounts', columns=("pk", "cursor"), condition=f"username = '{username}'", limit=1)
        return account[0] if account else (None, None)
