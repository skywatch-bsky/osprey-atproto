import logging

from osprey.worker.lib.osprey_logging import JsonLogFormatter, PrettyLogFormatter


def test_pretty_log_formatter_timestamp():
    formatter = PrettyLogFormatter()
    record = logging.LogRecord('recordy', logging.INFO, 'nopath', 44, 'i am a message', [], None)
    timestamps = [
        (0, '700101 00:00:00.000000'),
        (1571689240, '191021 20:20:40.000000'),
        (1571689240.837571, '191021 20:20:40.837571'),
        (1571689240.02831, '191021 20:20:40.028310'),
        (1571689240.9991823, '191021 20:20:40.999182'),
    ]
    for timestamp in timestamps:
        record.created = timestamp[0]
        assert formatter.format(record) == f'[I {timestamp[1]} nopath:44] i am a message'


def test_pretty_log_formatter_ddtrace():
    formatter = PrettyLogFormatter()
    record = logging.LogRecord('recordy', logging.INFO, 'nopath', 44, 'i am a message', [], None)
    record.created = 0
    setattr(record, 'dd.service', 'osprey')
    assert (
        formatter.format(record)
        == '[I 700101 00:00:00.000000 nopath:44] [dd.service=osprey] i am a message'
    )


def test_json_log_formatter_dtrace():
    formatter = JsonLogFormatter('%(asctime)s,%(name)s,%(levelname)s,%(message)s')
    record = logging.LogRecord('recordy', logging.INFO, 'nopath', 44, 'i am a message', [], None)
    record.created = 0
    record.msecs = 481.781005859375
    setattr(record, 'dd.service', 'osprey')
    assert formatter.format(record) == (
        '{"asctime": "1970-01-01 00:00:00.481", "name": "recordy", "levelname": "INFO", '
        + '"message": "i am a message", "dd.service": "osprey"}'
    )
