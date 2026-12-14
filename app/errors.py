class RequestError(Exception):
    def __init__(self, status, code, message, retryable=False):
        self.status = status
        self.error = {"code": code, "message": message, "retryable": retryable}


def reject_if(condition, status, code, message, retryable=False):
    if condition:
        raise RequestError(status, code, message, retryable)


def invalid_if(condition, message=None):
    if condition:
        if message is None:
            raise ValueError
        raise ValueError(message)
