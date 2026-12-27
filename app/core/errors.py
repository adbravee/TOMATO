"""One error format for every endpoint: {error, message, detail}."""
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse


class AppError(HTTPException):
    def __init__(self, status_code: int, error: str, message: str, detail=None):
        super().__init__(status_code=status_code, detail={"error": error, "message": message, "detail": detail})


async def app_error_handler(request: Request, exc: AppError):
    return JSONResponse(status_code=exc.status_code, content=exc.detail)
