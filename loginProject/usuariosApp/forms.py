from io import BytesIO
from itertools import cycle
import re

from PIL import Image, ImageOps
from django import forms
from django.contrib.auth.forms import PasswordResetForm, UserCreationForm
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import InMemoryUploadedFile, UploadedFile
from django.core.validators import RegexValidator

from usuariosApp.models import Comentario, Producto, Sede

MAX_IMAGE_SIZE_MB = 5
MAX_IMAGE_SIZE_BYTES = MAX_IMAGE_SIZE_MB * 1024 * 1024
MAX_IMAGE_DIMENSION = 4096
ALLOWED_IMAGE_FORMATS = {'JPEG', 'PNG', 'WEBP'}
MAX_PRECIO_CLP = 50_000_000


class ProductoForm(forms.ModelForm):
    class Meta:
        model = Producto
        fields = ['nombre', 'descripcion', 'precio', 'imagen', 'categoria', 'sede', 'acepta_envio']

    imagen = forms.ImageField(
        required=True,
        widget=forms.ClearableFileInput(
            attrs={'class': 'form-control-file', 'accept': 'image/jpeg,image/png,image/webp'}
        ),
        error_messages={
            'required': 'La imagen del producto es obligatoria.',
            'invalid': 'Sube una imagen válida (JPG, PNG o WebP).',
        }
    )

    categoria = forms.ChoiceField(
        choices=Producto.CATEGORIAS,
        required=True,
        widget=forms.Select(attrs={'class': 'form-control'}),
        error_messages={
            'required': 'Selecciona una categoría válida.',
        }
    )

    sede = forms.ModelChoiceField(
        queryset=Sede.objects.filter(activa=True),
        required=True,
        empty_label="Selecciona la sede de entrega...",
        widget=forms.Select(attrs={'class': 'form-control'}),
        error_messages={
            'required': 'Debes seleccionar una sede de INACAP para el producto.',
        }
    )

    acepta_envio = forms.BooleanField(
        required=False,
        label="Acepto realizar envíos por encomienda a estudiantes de otras regiones",
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'})
    )

    precio = forms.CharField(
        max_length=20,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Ej: 15.000'}),
        validators=[
            RegexValidator(
                r'^\$?\s*\d{1,3}(?:[.,]\d{3})+$|^\$?\s*\d+$',
                'El precio debe ser un monto entero en pesos chilenos (ej. 15000 o 15.000).'
            )
        ]
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field_name, field in self.fields.items():
            if field_name == 'imagen':
                field.widget.attrs.setdefault('class', 'form-control-file')
            elif field_name == 'acepta_envio':
                field.widget.attrs.setdefault('class', 'form-check-input')
            else:
                field.widget.attrs.setdefault('class', 'form-control')

    def clean_imagen(self):
        imagen = self.cleaned_data.get('imagen')
        if not imagen:
            return imagen

        if hasattr(imagen, 'size') and imagen.size > MAX_IMAGE_SIZE_BYTES:
            raise ValidationError(f"La imagen no puede superar los {MAX_IMAGE_SIZE_MB} MB.")

        # Solo validar y sanitizar si es un archivo recién subido (evita duplicar archivos existentes al editar)
        if isinstance(imagen, UploadedFile):
            try:
                imagen.seek(0)
                img_verify = Image.open(imagen)
                img_verify.verify()
                formato = (img_verify.format or '').upper()
            except Exception:
                raise ValidationError("El archivo subido está dañado o no es una imagen válida.")

            if formato not in ALLOWED_IMAGE_FORMATS:
                raise ValidationError("Formato de imagen no permitido. Usa JPG, PNG o WebP.")

            try:
                imagen.seek(0)
                img = Image.open(imagen)
                ancho, alto = img.size
                if ancho <= 0 or alto <= 0 or ancho > MAX_IMAGE_DIMENSION or alto > MAX_IMAGE_DIMENSION:
                    raise ValidationError(
                        f"Las dimensiones de la imagen no pueden superar los {MAX_IMAGE_DIMENSION}x{MAX_IMAGE_DIMENSION} píxeles."
                    )

                # Aplica orientación EXIF antes de eliminar todos los metadatos (GPS, cámara, etc.)
                img = ImageOps.exif_transpose(img)

                if formato == 'JPEG' and img.mode not in ('RGB', 'L'):
                    fondo = Image.new('RGB', img.size, (255, 255, 255))
                    if img.mode in ('RGBA', 'LA') or (img.mode == 'P' and 'transparency' in img.info):
                        img_rgba = img.convert('RGBA')
                        fondo.paste(img_rgba, mask=img_rgba.split()[3])
                        img = fondo
                    else:
                        img = img.convert('RGB')

                buffer = BytesIO()
                if formato == 'JPEG':
                    img.save(buffer, format='JPEG', quality=88, optimize=True)
                    content_type = 'image/jpeg'
                elif formato == 'PNG':
                    img.save(buffer, format='PNG', optimize=True)
                    content_type = 'image/png'
                else:
                    img.save(buffer, format='WEBP', quality=88)
                    content_type = 'image/webp'

                tamano_limpio = buffer.tell()
                buffer.seek(0)
                nombre_limpio = re.sub(r'[^\w.\-]', '_', imagen.name or 'producto.jpg')[:100]

                return InMemoryUploadedFile(
                    file=buffer,
                    field_name='imagen',
                    name=nombre_limpio,
                    content_type=content_type,
                    size=tamano_limpio,
                    charset=None,
                )
            except ValidationError:
                raise
            except Exception:
                raise ValidationError("No se pudo procesar la imagen subida. Intenta con otro archivo JPG, PNG o WebP.")

        return imagen

    def clean_nombre(self):
        nombre = self.cleaned_data.get('nombre', '').replace('\x00', '').strip()
        if len(nombre) < 3:
            raise ValidationError("El nombre del producto debe tener al menos 3 caracteres.")
        if len(nombre) > 100:
            raise ValidationError("El nombre del producto no puede superar los 100 caracteres.")
        return nombre[0].upper() + nombre[1:] if nombre else nombre

    def clean_descripcion(self):
        descripcion = self.cleaned_data.get('descripcion', '').replace('\x00', '').strip()
        if len(descripcion) < 10:
            raise ValidationError("La descripción debe tener al menos 10 caracteres.")
        if len(descripcion) > 2000:
            raise ValidationError("La descripción no puede superar los 2.000 caracteres.")
        return descripcion

    def clean_precio(self):
        raw = self.cleaned_data.get('precio', '').replace('$', '').strip()
        solo_digitos = re.sub(r'[.,\s]', '', raw)
        if not solo_digitos.isdigit():
            raise ValidationError("El precio debe ser un número entero válido.")

        valor = int(solo_digitos)
        if valor <= 0:
            raise ValidationError("El precio debe ser mayor a $0.")
        if valor > MAX_PRECIO_CLP:
            raise ValidationError(f"El precio no puede superar los ${MAX_PRECIO_CLP:,} CLP.".replace(',', '.'))

        return str(valor)


def validar_rut(rut: str) -> bool:
    if not rut:
        return False
    rut = rut.upper().strip().replace(".", "").replace("-", "")
    if len(rut) < 2:
        return False

    cuerpo, dv = rut[:-1], rut[-1:]
    if not cuerpo.isdigit():
        return False

    revertido = map(int, reversed(cuerpo))
    factors = cycle(range(2, 8))
    s = sum(d * f for d, f in zip(revertido, factors))
    res = (-s) % 11

    if str(res) == dv:
        return True
    if dv == "K" and res == 10:
        return True
    return False


class CustomUserCreationForm(UserCreationForm):
    region = forms.ChoiceField(
        choices=[('', 'Selecciona tu región...')] + Sede.REGIONES_CHILE,
        required=True,
        label="Región",
        error_messages={'required': 'Selecciona tu región.'}
    )
    sede = forms.ModelChoiceField(
        queryset=Sede.objects.filter(activa=True),
        required=True,
        empty_label="Primero selecciona una región...",
        label="Sede INACAP",
        error_messages={'required': 'Selecciona tu sede de INACAP.'}
    )

    class Meta:
        model = User
        fields = ('email', 'first_name', 'last_name', 'username', 'region', 'sede', 'password1', 'password2')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field_name, field in self.fields.items():
            if field_name in ('region', 'sede'):
                field.widget.attrs['class'] = 'form-select'
            else:
                field.widget.attrs['class'] = 'form-control'

    def clean_username(self):
        username = self.cleaned_data.get('username', '')
        if not username:
            return username

        rut_limpio = username.upper().replace(".", "").replace("-", "").strip()

        # Exigir formato de RUT chileno real: 7 u 8 dígitos + dígito verificador (0-9 o K)
        if not re.match(r'^\d{7,8}[0-9K]$', rut_limpio):
            raise ValidationError("Ingresa un RUT válido (ej: 12345678-9).")

        cuerpo = rut_limpio[:-1]
        dv = rut_limpio[-1]

        if int(cuerpo) < 1000000 or len(set(cuerpo)) == 1:
            raise ValidationError("El RUT ingresado no es válido.")

        if not validar_rut(rut_limpio):
            raise ValidationError("El dígito verificador del RUT no es válido.")

        rut_formateado = f"{int(cuerpo)}-{dv}"

        if User.objects.filter(username__iexact=rut_formateado).exists():
            raise ValidationError("Ya existe una cuenta registrada con este RUT.")

        return rut_formateado

    def clean_first_name(self):
        first_name = " ".join(self.cleaned_data.get('first_name', '').replace('\x00', '').split())
        if len(first_name) < 2:
            raise ValidationError("El nombre debe tener al menos 2 caracteres.")
        if len(first_name) > 150:
            raise ValidationError("El nombre no puede superar los 150 caracteres.")

        if not re.match(r'^[a-zA-ZáéíóúÁÉÍÓÚñÑüÜ\s]+$', first_name):
            raise ValidationError("El nombre solo debe contener letras, sin números ni símbolos.")

        return first_name.title()

    def clean_last_name(self):
        last_name = " ".join(self.cleaned_data.get('last_name', '').replace('\x00', '').split())
        if len(last_name) < 2:
            raise ValidationError("El apellido debe tener al menos 2 caracteres.")
        if len(last_name) > 150:
            raise ValidationError("El apellido no puede superar los 150 caracteres.")

        if not re.match(r'^[a-zA-ZáéíóúÁÉÍÓÚñÑüÜ\s]+$', last_name):
            raise ValidationError("El apellido solo debe contener letras, sin números ni símbolos.")

        return last_name.title()

    def clean_email(self):
        email = self.cleaned_data.get('email', '').strip().lower()
        if not email:
            raise ValidationError("El correo electrónico es obligatorio.")

        if not email.endswith('@inacapmail.cl') or len(email.split('@')[0]) < 2:
            raise ValidationError("Para registrarte en RexMarket debes usar tu correo institucional (@inacapmail.cl).")

        if User.objects.filter(email__iexact=email).exists():
            raise ValidationError("Este correo institucional ya está registrado en el sistema.")

        return email

    def clean(self):
        cleaned_data = super().clean()
        password = cleaned_data.get("password1")
        password_confirm = cleaned_data.get("password2")
        region = cleaned_data.get("region")
        sede = cleaned_data.get("sede")

        if password and password_confirm and password != password_confirm:
            self.add_error('password2', "Las contraseñas no coinciden. Por favor, inténtalo de nuevo.")

        if region and sede and sede.region != region:
            self.add_error('sede', "La sede seleccionada no pertenece a la región indicada.")

        return cleaned_data


class ComentarioForm(forms.ModelForm):
    class Meta:
        model = Comentario
        fields = ['comentario', 'valoracion']
        widgets = {
            'comentario': forms.Textarea(
                attrs={'class': 'form-control', 'rows': 3, 'placeholder': 'Comparte tu opinión sobre este producto...'}
            ),
            'valoracion': forms.NumberInput(attrs={'class': 'form-control', 'min': 1, 'max': 5}),
        }

    def clean_valoracion(self):
        valoracion = self.cleaned_data.get('valoracion')
        if valoracion is None or not (1 <= valoracion <= 5):
            raise ValidationError("La valoración debe estar entre 1 y 5 estrellas.")
        return valoracion

    def clean_comentario(self):
        texto = self.cleaned_data.get('comentario', '').replace('\x00', '').strip()
        if len(texto) < 3:
            raise ValidationError("El comentario debe tener al menos 3 caracteres.")
        if len(texto) > 1000:
            raise ValidationError("El comentario no puede superar los 1.000 caracteres.")
        return texto


class InstitutionalPasswordResetForm(PasswordResetForm):
    def clean_email(self):
        email = self.cleaned_data.get('email', '').strip().lower()
        if not email.endswith('@inacapmail.cl') or len(email.split('@')[0]) < 2:
            raise ValidationError(
                "Debes ingresar un correo institucional válido terminado en @inacapmail.cl."
            )
        return email