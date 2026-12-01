from enum import Enum


class UdfCategories(str, Enum):
    DATETIME = 'Datetime'
    DNS = 'DNS'
    EMAIL = 'Email'
    ENCODING = 'Encoding'
    ENGINE = 'Engine'
    ENTITY = 'Entity'
    HASH = 'Hash'
    HTTP = 'HTTP'
    IP = 'IP'
    PHONE = 'Phone'
    RANDOM = 'Random'
    STRING = 'String'
