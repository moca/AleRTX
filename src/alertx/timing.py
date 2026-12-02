"""Transport limits shared by Cycle admission and the AWS clients."""

MAX_WORKERS = 16
"""Maximum concurrent Request workers and connection pool size per client."""
CONNECT_SECONDS = 1
"""Socket connection timeout for every AWS client."""
READ_SECONDS = 2
"""Socket read timeout for calls other than CreateCapacityReservation."""
CREATE_READ_SECONDS = 5
"""Socket read timeout for CreateCapacityReservation."""
CALL_SECONDS = CONNECT_SECONDS + READ_SECONDS
"""Transport allowance for one ordinary call with no retry or backoff."""
CREATE_CALL_SECONDS = CONNECT_SECONDS + CREATE_READ_SECONDS
"""Transport allowance for one Create, including a replay."""
RETURN_SECONDS = 1
"""Lambda time reserved for collecting results and returning the response."""
