import datetime

from google.protobuf import timestamp_pb2 as _timestamp_pb2
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class ExecutionResult(_message.Message):
    __slots__ = ("action_id", "action_name", "action_data_json", "extracted_features_json", "error_traces_json", "sync", "timestamp")
    ACTION_ID_FIELD_NUMBER: _ClassVar[int]
    ACTION_NAME_FIELD_NUMBER: _ClassVar[int]
    ACTION_DATA_JSON_FIELD_NUMBER: _ClassVar[int]
    EXTRACTED_FEATURES_JSON_FIELD_NUMBER: _ClassVar[int]
    ERROR_TRACES_JSON_FIELD_NUMBER: _ClassVar[int]
    SYNC_FIELD_NUMBER: _ClassVar[int]
    TIMESTAMP_FIELD_NUMBER: _ClassVar[int]
    action_id: int
    action_name: str
    action_data_json: str
    extracted_features_json: str
    error_traces_json: str
    sync: bool
    timestamp: _timestamp_pb2.Timestamp
    def __init__(self, action_id: _Optional[int] = ..., action_name: _Optional[str] = ..., action_data_json: _Optional[str] = ..., extracted_features_json: _Optional[str] = ..., error_traces_json: _Optional[str] = ..., sync: bool = ..., timestamp: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ...) -> None: ...
