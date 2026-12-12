import abc
import codecs
import decimal
from collections.abc import (
    Callable,
)
from itertools import (
    accumulate,
)
from typing import (
    Any,
)

from eth_utils import (
    int_to_big_endian,
    is_address,
    is_boolean,
    is_bytes,
    is_integer,
    is_list_like,
    is_number,
    is_text,
    to_canonical_address,
)

from eth_abi.base import (
    BaseCoder,
    parse_tuple_type_str,
    parse_type_str,
)
from eth_abi.exceptions import (
    EncodingError,
    EncodingTypeError,
    IllegalValue,
    ValueOutOfBounds,
)
from eth_abi.utils.numeric import (
    TEN,
    abi_decimal_context,
    ceil32,
    compute_signed_fixed_bounds,
    compute_signed_integer_bounds,
    compute_unsigned_fixed_bounds,
    compute_unsigned_integer_bounds,
)
from eth_abi.utils.padding import (
    fpad,
    zpad,
    zpad_right,
)
from eth_abi.utils.string import (
    abbr,
)

_DEFAULT_IS_INTEGER = is_integer
_DEFAULT_IS_LIST_LIKE = is_list_like
_DEFAULT_IS_ADDRESS = is_address
_DEFAULT_IS_BOOLEAN = is_boolean
_DEFAULT_IS_BYTES = is_bytes
_DEFAULT_IS_TEXT = is_text


def _is_valid_type(checker: Callable[..., Any], value: Any) -> Any:
    if checker is _DEFAULT_IS_INTEGER and type(value) is int:
        return True
    # Drop our reference even if the checker raises, so a temporary checker is
    # released at the same point as with the previous inline call.
    try:
        return checker(value)
    finally:
        del checker


def _is_list_like(value: Any) -> bool:
    return (
        is_list_like is _DEFAULT_IS_LIST_LIKE
        and (type(value) is list or type(value) is tuple)
    ) or is_list_like(value)


class BaseEncoder(BaseCoder, metaclass=abc.ABCMeta):
    """
    Base class for all encoder classes.  Subclass this if you want to define a
    custom encoder class.  Subclasses must also implement
    :any:`BaseCoder.from_type_str`.
    """

    @abc.abstractmethod
    def encode(self, value: Any) -> bytes:  # pragma: no cover
        """
        Encodes the given value as a sequence of bytes.  Should raise
        :any:`exceptions.EncodingError` if ``value`` cannot be encoded.
        """

    @abc.abstractmethod
    def validate_value(self, value: Any) -> None:  # pragma: no cover
        """
        Checks whether or not the given value can be encoded by this encoder.
        If the given value cannot be encoded, must raise
        :any:`exceptions.EncodingError`.
        """

    @classmethod
    def invalidate_value(
        cls,
        value: Any,
        exc: type[Exception] = EncodingTypeError,
        msg: str | None = None,
    ) -> None:
        """
        Throws a standard exception for when a value is not encodable by an
        encoder.
        """
        raise exc(
            f"Value `{abbr(value)}` of type {type(value)} cannot be encoded by "
            f"{cls.__name__}{'' if msg is None else (': ' + msg)}"
        )

    def __call__(self, value: Any) -> bytes:
        return self.encode(value)

    def _encode_once(self, value: Any) -> bytes:
        if type(value) not in (int, str, bytes, bool, bytearray):
            raise _UseStandardEncoding
        if not vars(self).keys() <= _SCALAR_OPTIONS:
            raise _UseStandardEncoding
        if (
            type(self) in (UnsignedIntegerEncoder, SignedIntegerEncoder)
            and type(self).type_check_fn is not _DEFAULT_IS_INTEGER
        ):
            raise _UseStandardEncoding
        return self.encode(value)


class _UseStandardEncoding(Exception):
    pass


class TupleEncoder(BaseEncoder):
    encoders: list[BaseEncoder] | tuple[BaseEncoder, ...] | None = None
    _single_pass = False

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)

        self.is_dynamic = any(getattr(e, "is_dynamic", False) for e in self.encoders)
        if type(self) is not TupleEncoder:
            return
        self._single_pass = (
            type(self.encoders) in (list, tuple)
            and vars(self).keys() <= {"encoders", "is_dynamic"}
            and all(_is_builtin_encoder(e) for e in self.encoders)
        )
        if self._single_pass:
            self._fields = tuple(self.encoders)

    def validate(self):
        super().validate()

        if self.encoders is None:
            raise ValueError("`encoders` may not be none")

    def validate_value(self, value):
        if not _is_list_like(value):
            self.invalidate_value(
                value,
                msg="must be list-like object such as array or tuple",
            )

        if len(value) != len(self.encoders):
            self.invalidate_value(
                value,
                exc=ValueOutOfBounds,
                msg=f"value has {len(value)} items when {len(self.encoders)} "
                "were expected",
            )

        for item, encoder in zip(value, self.encoders, strict=False):
            try:
                encoder.validate_value(item)
            except AttributeError:
                encoder(item)

    def encode(self, values: Any) -> bytes:
        if (
            type(self) is TupleEncoder
            and self._single_pass
            and is_list_like is _DEFAULT_IS_LIST_LIKE
            and is_address is _DEFAULT_IS_ADDRESS
            and is_boolean is _DEFAULT_IS_BOOLEAN
            and is_bytes is _DEFAULT_IS_BYTES
            and is_text is _DEFAULT_IS_TEXT
        ):
            try:
                return self._encode_once(values)
            except (EncodingError, _UseStandardEncoding, UnicodeEncodeError):
                pass

        self.validate_value(values)

        raw_head_chunks = []
        tail_chunks = []
        is_static = True
        for value, encoder in zip(values, self.encoders, strict=False):
            if getattr(encoder, "is_dynamic", False):
                is_static = False
                raw_head_chunks.append(None)
                tail_chunks.append(encoder(value))
            else:
                raw_head_chunks.append(encoder(value))
                tail_chunks.append(b"")

        # Static tuples already consist entirely of their encoded head.  Keep
        # the general path for custom byte-like results, whose length methods
        # may have behavior beyond reporting the size of a bytes object.
        if is_static and all(type(chunk) is bytes for chunk in raw_head_chunks):
            return b"".join(raw_head_chunks)

        head_length = sum(32 if item is None else len(item) for item in raw_head_chunks)
        tail_offsets = (0,) + tuple(accumulate(map(len, tail_chunks[:-1])))
        head_chunks = tuple(
            encode_uint_256(head_length + offset) if chunk is None else chunk
            for chunk, offset in zip(raw_head_chunks, tail_offsets, strict=False)
        )

        encoded_value = b"".join(head_chunks + tuple(tail_chunks))
        return encoded_value

    def _encode_once(self, values: Any) -> bytes:
        if type(values) is not tuple and type(values) is not list:
            raise _UseStandardEncoding
        if not vars(self).keys() <= _TUPLE_OPTIONS:
            raise _UseStandardEncoding
        if type(self.encoders) is not tuple and type(self.encoders) is not list:
            raise _UseStandardEncoding
        if len(values) != len(self._fields) or len(self.encoders) != len(self._fields):
            raise _UseStandardEncoding

        chunks = []
        dynamic_indices = []
        for encoder, field, value in zip(
            self.encoders, self._fields, values, strict=True
        ):
            if encoder is not field:
                raise _UseStandardEncoding
            if encoder.is_dynamic:
                dynamic_indices.append(len(chunks))
            chunks.append(encoder._encode_once(value))
        if dynamic_indices:
            tails = [chunks[i] for i in dynamic_indices]
            offset = 32 * len(tails) + sum(map(len, chunks)) - sum(map(len, tails))
            for i, tail in zip(dynamic_indices, tails, strict=True):
                chunks[i] = encode_uint_256(offset)
                offset += len(tail)
            chunks.extend(tails)
        return b"".join(chunks)

    @parse_tuple_type_str
    def from_type_str(cls, abi_type, registry):
        encoders = tuple(
            registry.get_encoder(c.to_type_str()) for c in abi_type.components
        )

        return cls(encoders=encoders)


class FixedSizeEncoder(BaseEncoder):
    value_bit_size = None
    data_byte_size = None
    encode_fn: Callable[..., Any] | None = None
    type_check_fn: Callable[..., Any] | None = None
    is_big_endian = None

    def validate(self):
        super().validate()

        if self.value_bit_size is None:
            raise ValueError("`value_bit_size` may not be none")
        if self.data_byte_size is None:
            raise ValueError("`data_byte_size` may not be none")
        if self.encode_fn is None:
            raise ValueError("`encode_fn` may not be none")
        if self.is_big_endian is None:
            raise ValueError("`is_big_endian` may not be none")

        if self.value_bit_size % 8 != 0:
            raise ValueError(
                f"Invalid value bit size: {self.value_bit_size}. "
                "Must be a multiple of 8"
            )

        if self.value_bit_size > self.data_byte_size * 8:
            raise ValueError("Value byte size exceeds data size")

    def validate_value(self, value):
        raise NotImplementedError("Must be implemented by subclasses")

    def encode(self, value):
        self.validate_value(value)
        if self.encode_fn is None:
            raise AssertionError("`encode_fn` is None")
        base_encoded_value = self.encode_fn(value)

        if self.is_big_endian:
            padded_encoded_value = zpad(base_encoded_value, self.data_byte_size)
        else:
            padded_encoded_value = zpad_right(base_encoded_value, self.data_byte_size)

        return padded_encoded_value


class Fixed32ByteSizeEncoder(FixedSizeEncoder):
    data_byte_size = 32


class BooleanEncoder(Fixed32ByteSizeEncoder):
    value_bit_size = 8
    is_big_endian = True

    @classmethod
    def validate_value(cls, value):
        if not is_boolean(value):
            cls.invalidate_value(value)

    @classmethod
    def encode_fn(cls, value):
        if value is True:
            return b"\x01"
        elif value is False:
            return b"\x00"
        else:
            raise ValueError("Invariant")

    @parse_type_str("bool")
    def from_type_str(cls, abi_type, registry):
        return cls()


class PackedBooleanEncoder(BooleanEncoder):
    data_byte_size = 1


class NumberEncoder(Fixed32ByteSizeEncoder):
    is_big_endian = True
    bounds_fn: Callable[..., Any] | None = None
    illegal_value_fn: Callable[..., Any] | None = None
    type_check_fn: Callable[..., Any] | None = None

    def validate(self):
        super().validate()

        if self.bounds_fn is None:
            raise ValueError("`bounds_fn` cannot be null")
        if self.type_check_fn is None:
            raise ValueError("`type_check_fn` cannot be null")

    def validate_value(self, value):
        if self.type_check_fn is None:
            raise AssertionError("`type_check_fn` is None")
        if not _is_valid_type(self.type_check_fn, value):
            self.invalidate_value(value)

        illegal_value = self.illegal_value_fn is not None and self.illegal_value_fn(
            value
        )
        if illegal_value:
            self.invalidate_value(value, exc=IllegalValue)

        if self.bounds_fn is None:
            raise AssertionError("`bounds_fn` is None")
        lower_bound, upper_bound = self.bounds_fn(self.value_bit_size)
        if value < lower_bound or value > upper_bound:
            self.invalidate_value(
                value,
                exc=ValueOutOfBounds,
                msg=f"Cannot be encoded in {self.value_bit_size} bits. Must be bounded "
                f"between [{lower_bound}, {upper_bound}].",
            )


class UnsignedIntegerEncoder(NumberEncoder):
    encode_fn = staticmethod(int_to_big_endian)
    bounds_fn = staticmethod(compute_unsigned_integer_bounds)
    type_check_fn = staticmethod(is_integer)

    @parse_type_str("uint")
    def from_type_str(cls, abi_type, registry):
        return cls(value_bit_size=abi_type.sub)


encode_uint_256 = UnsignedIntegerEncoder(value_bit_size=256, data_byte_size=32)


class PackedUnsignedIntegerEncoder(UnsignedIntegerEncoder):
    @parse_type_str("uint")
    def from_type_str(cls, abi_type, registry):
        return cls(
            value_bit_size=abi_type.sub,
            data_byte_size=abi_type.sub // 8,
        )


class SignedIntegerEncoder(NumberEncoder):
    bounds_fn = staticmethod(compute_signed_integer_bounds)
    type_check_fn = staticmethod(is_integer)

    def encode_fn(self, value):
        return int_to_big_endian(value % (2**self.value_bit_size))

    def encode(self, value):
        self.validate_value(value)
        base_encoded_value = self.encode_fn(value)

        if value >= 0:
            padded_encoded_value = zpad(base_encoded_value, self.data_byte_size)
        else:
            padded_encoded_value = fpad(base_encoded_value, self.data_byte_size)

        return padded_encoded_value

    @parse_type_str("int")
    def from_type_str(cls, abi_type, registry):
        return cls(value_bit_size=abi_type.sub)


class PackedSignedIntegerEncoder(SignedIntegerEncoder):
    @parse_type_str("int")
    def from_type_str(cls, abi_type, registry):
        return cls(
            value_bit_size=abi_type.sub,
            data_byte_size=abi_type.sub // 8,
        )


class BaseFixedEncoder(NumberEncoder):
    frac_places = None

    @staticmethod
    def type_check_fn(value):
        return is_number(value) and not isinstance(value, float)

    @staticmethod
    def illegal_value_fn(value):
        if isinstance(value, decimal.Decimal):
            return value.is_nan() or value.is_infinite()

        return False

    def validate_value(self, value):
        super().validate_value(value)

        with decimal.localcontext(abi_decimal_context):
            residue = value % (TEN**-self.frac_places)

        if residue > 0:
            self.invalidate_value(
                value,
                exc=IllegalValue,
                msg=f"residue {repr(residue)} outside allowed fractional precision of "
                f"{self.frac_places}",
            )

    def validate(self):
        super().validate()

        if self.frac_places is None:
            raise ValueError("must specify `frac_places`")

        if self.frac_places <= 0 or self.frac_places > 80:
            raise ValueError("`frac_places` must be in range (0, 80]")


class UnsignedFixedEncoder(BaseFixedEncoder):
    def bounds_fn(self, value_bit_size):
        return compute_unsigned_fixed_bounds(self.value_bit_size, self.frac_places)

    def encode_fn(self, value):
        with decimal.localcontext(abi_decimal_context):
            scaled_value = value * TEN**self.frac_places
            integer_value = int(scaled_value)

        return int_to_big_endian(integer_value)

    @parse_type_str("ufixed")
    def from_type_str(cls, abi_type, registry):
        value_bit_size, frac_places = abi_type.sub

        return cls(
            value_bit_size=value_bit_size,
            frac_places=frac_places,
        )


class PackedUnsignedFixedEncoder(UnsignedFixedEncoder):
    @parse_type_str("ufixed")
    def from_type_str(cls, abi_type, registry):
        value_bit_size, frac_places = abi_type.sub

        return cls(
            value_bit_size=value_bit_size,
            data_byte_size=value_bit_size // 8,
            frac_places=frac_places,
        )


class SignedFixedEncoder(BaseFixedEncoder):
    def bounds_fn(self, value_bit_size):
        return compute_signed_fixed_bounds(self.value_bit_size, self.frac_places)

    def encode_fn(self, value):
        with decimal.localcontext(abi_decimal_context):
            scaled_value = value * TEN**self.frac_places
            integer_value = int(scaled_value)

        unsigned_integer_value = integer_value % (2**self.value_bit_size)

        return int_to_big_endian(unsigned_integer_value)

    def encode(self, value):
        self.validate_value(value)
        base_encoded_value = self.encode_fn(value)

        if value >= 0:
            padded_encoded_value = zpad(base_encoded_value, self.data_byte_size)
        else:
            padded_encoded_value = fpad(base_encoded_value, self.data_byte_size)

        return padded_encoded_value

    @parse_type_str("fixed")
    def from_type_str(cls, abi_type, registry):
        value_bit_size, frac_places = abi_type.sub

        return cls(
            value_bit_size=value_bit_size,
            frac_places=frac_places,
        )


class PackedSignedFixedEncoder(SignedFixedEncoder):
    @parse_type_str("fixed")
    def from_type_str(cls, abi_type, registry):
        value_bit_size, frac_places = abi_type.sub

        return cls(
            value_bit_size=value_bit_size,
            data_byte_size=value_bit_size // 8,
            frac_places=frac_places,
        )


class AddressEncoder(Fixed32ByteSizeEncoder):
    value_bit_size = 20 * 8
    encode_fn = staticmethod(to_canonical_address)
    is_big_endian = True

    @classmethod
    def validate_value(cls, value):
        if not is_address(value):
            cls.invalidate_value(value)

    def validate(self):
        super().validate()

        if self.value_bit_size != 20 * 8:
            raise ValueError("Addresses must be 160 bits in length")

    @parse_type_str("address")
    def from_type_str(cls, abi_type, registry):
        return cls()


class PackedAddressEncoder(AddressEncoder):
    data_byte_size = 20


class BytesEncoder(Fixed32ByteSizeEncoder):
    is_big_endian = False

    def validate_value(self, value):
        if not is_bytes(value):
            self.invalidate_value(value)

        byte_size = self.value_bit_size // 8
        if len(value) > byte_size:
            self.invalidate_value(
                value,
                exc=ValueOutOfBounds,
                msg=f"exceeds total byte size for bytes{byte_size} encoding",
            )

    @staticmethod
    def encode_fn(value):
        return value

    @parse_type_str("bytes")
    def from_type_str(cls, abi_type, registry):
        return cls(value_bit_size=abi_type.sub * 8)


class PackedBytesEncoder(BytesEncoder):
    @parse_type_str("bytes")
    def from_type_str(cls, abi_type, registry):
        return cls(
            value_bit_size=abi_type.sub * 8,
            data_byte_size=abi_type.sub,
        )


class ByteStringEncoder(BaseEncoder):
    is_dynamic = True

    @classmethod
    def validate_value(cls, value):
        if not is_bytes(value):
            cls.invalidate_value(value)

    @classmethod
    def encode(cls, value):
        cls.validate_value(value)
        value_length = len(value)

        encoded_size = encode_uint_256(value_length)
        padded_value = zpad_right(value, ceil32(value_length))

        return encoded_size + padded_value

    @parse_type_str("bytes")
    def from_type_str(cls, abi_type, registry):
        return cls()


class PackedByteStringEncoder(ByteStringEncoder):
    is_dynamic = False

    @classmethod
    def encode(cls, value):
        cls.validate_value(value)
        return value


class TextStringEncoder(BaseEncoder):
    is_dynamic = True

    @classmethod
    def validate_value(cls, value):
        if not is_text(value):
            cls.invalidate_value(value)

    @classmethod
    def encode(cls, value):
        cls.validate_value(value)

        value_as_bytes = codecs.encode(value, "utf8")
        value_length = len(value_as_bytes)

        encoded_size = encode_uint_256(value_length)
        padded_value = zpad_right(value_as_bytes, ceil32(value_length))

        return encoded_size + padded_value

    @parse_type_str("string")
    def from_type_str(cls, abi_type, registry):
        return cls()


class PackedTextStringEncoder(TextStringEncoder):
    is_dynamic = False

    @classmethod
    def encode(cls, value):
        cls.validate_value(value)
        return codecs.encode(value, "utf8")


class BaseArrayEncoder(BaseEncoder):
    item_encoder = None

    def validate(self):
        super().validate()

        if self.item_encoder is None:
            raise ValueError("`item_encoder` may not be none")

    def validate_value(self, value):
        if not _is_list_like(value):
            self.invalidate_value(
                value,
                msg="must be list-like such as array or tuple",
            )

        for item in value:
            self.item_encoder.validate_value(item)

    def encode_elements(self, value):
        self.validate_value(value)

        item_encoder = self.item_encoder
        if item_encoder is None:
            raise AssertionError("`item_encoder` is None")
        tail_chunks = tuple(item_encoder(i) for i in value)
        return BaseArrayEncoder._join_elements(value, item_encoder, tail_chunks)

    def _encode_once(self, value: Any) -> bytes:
        if type(value) is not tuple and type(value) is not list:
            raise _UseStandardEncoding
        if not vars(self).keys() <= _ARRAY_OPTIONS:
            raise _UseStandardEncoding
        if type(self) is SizedArrayEncoder and len(value) != self.array_size:
            raise _UseStandardEncoding

        item_encoder = self.item_encoder
        if not _is_builtin_encoder(item_encoder):
            raise _UseStandardEncoding
        tail_chunks = tuple(map(item_encoder._encode_once, value))
        elements = BaseArrayEncoder._join_elements(value, item_encoder, tail_chunks)
        if type(self) is DynamicArrayEncoder:
            return encode_uint_256(len(value)) + elements
        return elements

    @staticmethod
    def _join_elements(
        value: Any, item_encoder: BaseEncoder, tail_chunks: tuple[bytes, ...]
    ) -> bytes:
        items_are_dynamic = getattr(item_encoder, "is_dynamic", False)
        if not items_are_dynamic or len(value) == 0:
            return b"".join(tail_chunks)

        head_length = 32 * len(value)
        tail_offsets = (0,) + tuple(accumulate(map(len, tail_chunks[:-1])))
        head_chunks = tuple(
            encode_uint_256(head_length + offset) for offset in tail_offsets
        )
        return b"".join(head_chunks + tail_chunks)

    @parse_type_str(with_arrlist=True)
    def from_type_str(cls, abi_type, registry):
        item_encoder = registry.get_encoder(abi_type.item_type.to_type_str())

        array_spec = abi_type.arrlist[-1]
        if len(array_spec) == 1:
            # If array dimension is fixed
            return SizedArrayEncoder(
                array_size=array_spec[0],
                item_encoder=item_encoder,
            )
        else:
            # If array dimension is dynamic
            return DynamicArrayEncoder(item_encoder=item_encoder)


class PackedArrayEncoder(BaseArrayEncoder):
    array_size = None

    def validate_value(self, value):
        super().validate_value(value)

        if self.array_size is not None and len(value) != self.array_size:
            self.invalidate_value(
                value,
                exc=ValueOutOfBounds,
                msg=f"value has {len(value)} items when {self.array_size} were "
                "expected",
            )

    def encode(self, value):
        encoded_elements = self.encode_elements(value)

        return encoded_elements

    @parse_type_str(with_arrlist=True)
    def from_type_str(cls, abi_type, registry):
        item_encoder = registry.get_encoder(abi_type.item_type.to_type_str())

        array_spec = abi_type.arrlist[-1]
        if len(array_spec) == 1:
            return cls(
                array_size=array_spec[0],
                item_encoder=item_encoder,
            )
        else:
            return cls(item_encoder=item_encoder)


class SizedArrayEncoder(BaseArrayEncoder):
    array_size = None

    def __init__(self, **kwargs):
        super().__init__(**kwargs)

        self.is_dynamic = self.item_encoder.is_dynamic

    def validate(self):
        super().validate()

        if self.array_size is None:
            raise ValueError("`array_size` may not be none")

    def validate_value(self, value):
        super().validate_value(value)

        if len(value) != self.array_size:
            self.invalidate_value(
                value,
                exc=ValueOutOfBounds,
                msg=f"value has {len(value)} items when {self.array_size} were "
                "expected",
            )

    def encode(self, value):
        encoded_elements = self.encode_elements(value)

        return encoded_elements


class DynamicArrayEncoder(BaseArrayEncoder):
    is_dynamic = True

    def encode(self, value):
        encoded_size = encode_uint_256(len(value))
        encoded_elements = self.encode_elements(value)
        encoded_value = encoded_size + encoded_elements

        return encoded_value


_TUPLE_OPTIONS = frozenset({"encoders", "is_dynamic", "_single_pass", "_fields"})
_ARRAY_OPTIONS = frozenset({"item_encoder", "array_size", "is_dynamic"})
_SCALAR_OPTIONS = frozenset({"value_bit_size", "data_byte_size"})
_SCALAR_ENCODERS = (
    UnsignedIntegerEncoder,
    SignedIntegerEncoder,
    BooleanEncoder,
    AddressEncoder,
    BytesEncoder,
    ByteStringEncoder,
    TextStringEncoder,
)


def _is_builtin_encoder(encoder: Any) -> bool:
    if type(encoder) is TupleEncoder:
        return encoder._single_pass
    if type(encoder) in (SizedArrayEncoder, DynamicArrayEncoder):
        return vars(encoder).keys() <= _ARRAY_OPTIONS and _is_builtin_encoder(
            encoder.item_encoder
        )
    return type(encoder) in _SCALAR_ENCODERS and vars(encoder).keys() <= _SCALAR_OPTIONS
